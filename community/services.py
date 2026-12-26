from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.mail import EmailMessage
from django.db import transaction
from django.db.models import Case, IntegerField, Q, Value, When
from django.utils import timezone

from accounts.services import get_approved_children
from bookings.models import Lesson
from tutors.models import TutorProfile

from .models import ModerationAuditEntry, Report

User = get_user_model()
REPORT_LIMIT_PER_HOUR = 5
REPORT_WINDOW = timedelta(hours=1)


class ReportSubmissionError(Exception):
    pass


class ModerationActionError(Exception):
    pass


def _send_safeguarding_report_email(report_id, recipients):
    message = EmailMessage(
        subject="Safeguarding report received",
        body=(
            "A safeguarding report has been submitted. "
            f"Review report reference {report_id} in the staff report queue."
        ),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=recipients,
    )
    if message.send(fail_silently=False) != 1:
        raise RuntimeError("The safeguarding report notification could not be sent.")


def report_target_is_allowed(reporter, target):
    if isinstance(target, TutorProfile):
        return TutorProfile.objects.publicly_visible().filter(pk=target.pk).exists()
    if not isinstance(target, User) or target.pk == reporter.pk:
        return False
    reporter_shared = (
        Q(tutor__user=reporter)
        | Q(student=reporter)
        | Q(booked_by=reporter)
    )
    target_shared = (
        Q(tutor__user=target)
        | Q(student=target)
        | Q(booked_by=target)
    )
    if Lesson.objects.filter(reporter_shared & target_shared).exists():
        return True
    return (
        reporter.role == User.Role.PARENT
        and Lesson.objects.filter(
            student__in=get_approved_children(reporter),
        )
        .filter(target_shared)
        .exists()
    )


def submit_report(*, reporter, target, category, details):
    if not reporter.is_authenticated or not reporter.is_active:
        raise ReportSubmissionError("You must be signed in to submit a report.")
    if category not in Report.Category.values:
        raise ReportSubmissionError("Choose a valid report category.")
    details = (details or "").strip()
    if not details:
        raise ReportSubmissionError("Report details are required.")
    if len(details) > 3000:
        raise ReportSubmissionError("Report details cannot exceed 3000 characters.")
    if not report_target_is_allowed(reporter, target):
        raise ReportSubmissionError("You cannot report this person or profile.")

    now = timezone.now()
    try:
        with transaction.atomic():
            locked_reporter = User.objects.select_for_update().get(pk=reporter.pk)
            recent_count = Report.objects.filter(
                reporter=locked_reporter,
                created_at__gte=now - REPORT_WINDOW,
            ).count()
            if recent_count >= REPORT_LIMIT_PER_HOUR:
                raise ReportSubmissionError(
                    "You have reached the report limit. Please try again later."
                )

            report = Report.objects.create(
                reporter=locked_reporter,
                target_content_type=ContentType.objects.get_for_model(target),
                target_object_id=target.pk,
                category=category,
                details=details,
            )
            if category == Report.Category.SAFEGUARDING:
                recipients = list(
                    User.objects.filter(is_active=True, is_staff=True)
                    .exclude(email="")
                    .values_list("email", flat=True)
                )
                if not recipients:
                    raise ReportSubmissionError(
                        "No staff notification recipients are configured."
                    )
                transaction.on_commit(
                    lambda report_pk=report.pk, recipient_list=recipients: (
                        _send_safeguarding_report_email(
                            report_pk,
                            recipient_list,
                        )
                    )
                )
    except User.DoesNotExist as error:
        raise ReportSubmissionError(
            "You must be signed in to submit a report."
        ) from error
    return report


def staff_report_queryset():
    return (
        Report.objects.select_related(
            "reporter",
            "handled_by",
            "target_content_type",
        )
        .prefetch_related("target")
        .annotate(
            safeguarding_priority=Case(
                When(category=Report.Category.SAFEGUARDING, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            ),
        )
        .order_by("safeguarding_priority", "created_at", "pk")
    )


def _require_moderation_permission(actor, permission):
    if (
        not actor.is_authenticated
        or not actor.is_active
        or not actor.is_staff
        or not actor.has_perm(permission)
    ):
        raise ModerationActionError("You do not have permission to moderate.")


def _clean_reason(reason):
    reason = (reason or "").strip()
    if not reason:
        raise ModerationActionError("A reason is required.")
    if len(reason) > 1000:
        raise ModerationActionError("The reason cannot exceed 1000 characters.")
    return reason


def hide_tutor_profile(*, profile_id, actor, reason):
    _require_moderation_permission(actor, "community.moderate_accounts")
    reason = _clean_reason(reason)
    with transaction.atomic():
        profile = (
            TutorProfile.objects.select_for_update()
            .filter(pk=profile_id)
            .first()
        )
        if profile is None:
            raise ModerationActionError("Tutor profile not found.")
        if profile.is_hidden:
            return profile
        profile.is_hidden = True
        profile.is_published = False
        profile.save(update_fields=("is_hidden", "is_published", "updated_at"))
        ModerationAuditEntry.objects.create(
            actor=actor,
            target_content_type=ContentType.objects.get_for_model(profile),
            target_object_id=profile.pk,
            action=ModerationAuditEntry.Action.PROFILE_HIDDEN,
            reason=reason,
        )
        return profile


def suspend_account(*, user_id, actor, reason):
    _require_moderation_permission(actor, "community.moderate_accounts")
    reason = _clean_reason(reason)
    with transaction.atomic():
        target_user = (
            User.objects.select_for_update()
            .filter(pk=user_id)
            .first()
        )
        if target_user is None:
            raise ModerationActionError("Account not found.")
        if target_user.is_suspended:
            return target_user
        was_active = target_user.is_active
        target_user.is_suspended = True
        target_user.is_active = False
        target_user.save(update_fields=("is_suspended", "is_active", "updated_at"))
        ModerationAuditEntry.objects.create(
            actor=actor,
            target_content_type=ContentType.objects.get_for_model(target_user),
            target_object_id=target_user.pk,
            action=ModerationAuditEntry.Action.ACCOUNT_SUSPENDED,
            reason=reason,
            was_active=was_active,
        )
        from bookings.services import cancel_future_lessons_for_user

        cancel_future_lessons_for_user(target_user)
        return target_user


def restore_account(*, user_id, actor, reason):
    _require_moderation_permission(actor, "community.moderate_accounts")
    reason = _clean_reason(reason)
    with transaction.atomic():
        target_user = (
            User.objects.select_for_update()
            .filter(pk=user_id)
            .first()
        )
        if target_user is None:
            raise ModerationActionError("Account not found.")
        if not target_user.is_suspended:
            return target_user
        previous_suspension = (
            ModerationAuditEntry.objects.filter(
                target_content_type=ContentType.objects.get_for_model(target_user),
                target_object_id=target_user.pk,
                action=ModerationAuditEntry.Action.ACCOUNT_SUSPENDED,
            )
            .order_by("-created_at", "-pk")
            .first()
        )
        was_active = (
            previous_suspension.was_active
            if previous_suspension is not None
            else False
        )
        target_user.is_suspended = False
        target_user.is_active = was_active
        target_user.save(update_fields=("is_suspended", "is_active", "updated_at"))
        ModerationAuditEntry.objects.create(
            actor=actor,
            target_content_type=ContentType.objects.get_for_model(target_user),
            target_object_id=target_user.pk,
            action=ModerationAuditEntry.Action.ACCOUNT_RESTORED,
            reason=reason,
            was_active=was_active,
        )
        return target_user
