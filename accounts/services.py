import hashlib
import hmac
from datetime import date, timedelta

from django.conf import settings
from django.db import IntegrityError, models, transaction
from django.db.models import F, Q
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils import timezone

from .models import (
    ParentLink,
    ParentLinkLookupLimit,
    ParentProfile,
    StudentProfile,
    User,
)

USER_FAILURE_LIMIT = 5
IP_FAILURE_LIMIT = 20
FAILURE_WINDOW = timedelta(hours=1)


class ParentCodeLookupRefused(Exception):
    """Raised when a code is invalid or lookup attempts are rate limited."""


class ActiveParentLinkExists(Exception):
    """Raised when a student already has an active parent link."""


def normalize_parent_link_code(code):
    return code.upper().replace(" ", "").replace("-", "")


def format_parent_link_code(code):
    return f"{code[:4]}-{code[4:]}"


def _ip_key(ip_address):
    return hmac.new(
        settings.SECRET_KEY.encode(),
        ip_address.encode(),
        hashlib.sha256,
    ).hexdigest()


def _counter(scope, key, now):
    try:
        counter, _ = ParentLinkLookupLimit.objects.get_or_create(
            scope=scope,
            key=key,
            defaults={"window_started_at": now},
        )
    except IntegrityError:
        counter = ParentLinkLookupLimit.objects.get(scope=scope, key=key)
    return counter


def lookup_parent_by_code(code, requesting_user, ip_address):
    now = timezone.now()
    keys = (
        (ParentLinkLookupLimit.Scope.USER, str(requesting_user.pk)),
        (ParentLinkLookupLimit.Scope.IP, _ip_key(ip_address)),
    )
    normalized_code = normalize_parent_link_code(code)
    refused = False
    parent = None

    with transaction.atomic():
        for scope, key in keys:
            _counter(scope, key, now)

        counters = list(
            ParentLinkLookupLimit.objects.select_for_update()
            .filter(
                models.Q(scope=keys[0][0], key=keys[0][1])
                | models.Q(scope=keys[1][0], key=keys[1][1])
            )
            .order_by("pk")
        )
        limits = {
            ParentLinkLookupLimit.Scope.USER: USER_FAILURE_LIMIT,
            ParentLinkLookupLimit.Scope.IP: IP_FAILURE_LIMIT,
        }
        for counter in counters:
            if now - counter.window_started_at >= FAILURE_WINDOW:
                ParentLinkLookupLimit.objects.filter(pk=counter.pk).update(
                    window_started_at=now,
                    failures=0,
                )
                counter.window_started_at = now
                counter.failures = 0

        if any(counter.failures >= limits[counter.scope] for counter in counters):
            refused = True
        else:
            parent = (
                ParentProfile.objects.select_related("user")
                .filter(
                    link_code__iexact=normalized_code,
                    user__role=User.Role.PARENT,
                    user__is_active=True,
                )
                .filter(
                    models.Q(user__email_verified_at__isnull=False)
                    | models.Q(user__is_superuser=True)
                )
                .first()
            )
            if parent is None:
                for counter in counters:
                    ParentLinkLookupLimit.objects.filter(pk=counter.pk).update(
                        failures=F("failures") + 1,
                    )
                refused = True

    if refused:
        raise ParentCodeLookupRefused("Unable to find a parent for this code.")
    return parent


def request_parent_link(student, parent):
    with transaction.atomic():
        User.objects.select_for_update().get(pk=student.pk)
        student_profile = StudentProfile.objects.select_for_update().get(
            user_id=student.pk,
        )
        now = timezone.now()
        adult_consent_at = None if student_profile.is_minor else now
        active_link = ParentLink.objects.filter(
            student=student,
            status__in=(ParentLink.Status.PENDING, ParentLink.Status.APPROVED),
        ).first()
        if active_link is not None:
            if active_link.parent_id == parent.pk:
                if (
                    adult_consent_at is not None
                    and active_link.adult_consent_at is None
                ):
                    active_link.adult_consent_at = adult_consent_at
                    active_link.save(
                        update_fields=("adult_consent_at", "updated_at")
                    )
                return active_link
            raise ActiveParentLinkExists

        try:
            with transaction.atomic():
                link = ParentLink.objects.create(
                    student=student,
                    parent=parent,
                    adult_consent_at=adult_consent_at,
                )
                from notifications.models import Notification
                from notifications.services import notify_users

                notify_users(
                    recipients=(parent,),
                    notification_type=Notification.Type.PARENT_LINK_REQUESTED,
                    safe_link=reverse("accounts:parent_dashboard"),
                    dedupe_key=f"parent-link:{link.pk}:requested",
                )
                return link
        except IntegrityError as error:
            active_link = ParentLink.objects.filter(
                student=student,
                status__in=(ParentLink.Status.PENDING, ParentLink.Status.APPROVED),
            ).first()
            if active_link is not None and active_link.parent_id == parent.pk:
                return active_link
            raise ActiveParentLinkExists from error


def get_approved_children(parent):
    parent_user = getattr(parent, "user", parent)
    if (
        not parent_user.is_active
        or not parent_user.is_email_verified
        or parent_user.role != User.Role.PARENT
    ):
        return User.objects.none()

    today = timezone.localdate()
    try:
        adult_cutoff = date(today.year - 18, today.month, today.day)
    except ValueError:
        adult_cutoff = date(today.year - 18, 2, 28)

    return (
        User.objects.filter(
            parent_links__parent=parent_user,
            parent_links__status=ParentLink.Status.APPROVED,
            role=User.Role.STUDENT,
        )
        .filter(
            Q(
                parent_links__student__student_profile__date_of_birth__isnull=True
            )
            | Q(
                parent_links__student__student_profile__date_of_birth__gt=adult_cutoff
            )
            | Q(parent_links__adult_consent_at__isnull=False)
        )
        .annotate(
            parent_linked_at=Coalesce(
                F("parent_links__decided_at"),
                F("parent_links__requested_at"),
            )
        )
        .select_related("student_profile")
    )


def decide_parent_link(link, decision):
    if link.status == decision:
        return link
    if link.status != ParentLink.Status.PENDING:
        return None

    link.status = decision
    link.decided_at = timezone.now()
    link.save(update_fields=("status", "decided_at", "updated_at"))
    from notifications.models import Notification
    from notifications.services import current_parent_recipients, notify_users

    event_key = f"parent-link:{link.pk}:decision:{decision}"
    notify_users(
        recipients=(link.student,),
        notification_type=Notification.Type.PARENT_LINK_DECIDED,
        safe_link=reverse("accounts:student_dashboard"),
        dedupe_key=f"{event_key}:student",
    )
    parent_recipients = [link.parent]
    if link.student.student_profile.is_minor:
        parent_recipients.extend(current_parent_recipients(link.student))
    notify_users(
        recipients=parent_recipients,
        notification_type=Notification.Type.PARENT_LINK_DECIDED,
        safe_link=reverse("accounts:parent_dashboard"),
        dedupe_key=f"{event_key}:parent",
    )
    return link


def cancel_parent_link(link):
    if link.status == ParentLink.Status.CANCELLED:
        return link
    if link.status != ParentLink.Status.PENDING:
        return None

    link.status = ParentLink.Status.CANCELLED
    link.decided_at = timezone.now()
    link.save(update_fields=("status", "decided_at", "updated_at"))
    return link


def end_parent_link(link):
    if link.status == ParentLink.Status.ENDED:
        return link
    if link.status != ParentLink.Status.APPROVED:
        return None

    link.status = ParentLink.Status.ENDED
    link.ended_at = timezone.now()
    link.save(update_fields=("status", "ended_at", "updated_at"))
    return link
