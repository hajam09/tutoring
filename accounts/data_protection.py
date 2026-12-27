import json
import uuid
import zipfile
from datetime import date, datetime
from io import BytesIO
from pathlib import Path, PurePosixPath

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Exists, OuterRef, Prefetch, Q
from django.utils import timezone

from bookings.models import Lesson
from community.models import (
    CommunityComment,
    ContactEnquiry,
    Conversation,
    Message,
    Reaction,
    Report,
    Review,
    TutorQuestion,
)
from tutors.models import (
    Education,
    Favourite,
    SubjectOffered,
    TutorBadge,
    TutorProfile,
    TutorQualification,
)
from payments.models import PaymentEntry
from notifications.models import Notification

from .models import (
    DataExportAudit,
    DeletionRequest,
    LegalAcceptance,
    ParentLink,
    ParentProfile,
    StudentProfile,
    User,
    generate_parent_link_code,
)


def current_legal_versions():
    return settings.TERMS_VERSION, settings.PRIVACY_NOTICE_VERSION


def record_legal_acceptance(user, accepted_by=None):
    terms_version, privacy_version = current_legal_versions()
    return LegalAcceptance.objects.create(
        user=user,
        accepted_by=accepted_by or user,
        terms_version=terms_version,
        privacy_version=privacy_version,
    )


def has_current_legal_acceptance(user):
    terms_version, privacy_version = current_legal_versions()
    return LegalAcceptance.objects.filter(
        user=user,
        terms_version=terms_version,
        privacy_version=privacy_version,
    ).exists()


def needs_parent_legal_acceptance(user):
    if user.role != User.Role.STUDENT:
        return False
    try:
        profile = user.student_profile
    except StudentProfile.DoesNotExist:
        return True
    return profile.date_of_birth is None or profile.age < 13


def withdraw_child_consent(parent, child):
    from bookings.services import cancel_future_lessons_for_user

    if (
        parent.role != User.Role.PARENT
        or not parent.is_active
        or not parent.is_email_verified
    ):
        raise PermissionDenied

    now = timezone.now()
    with transaction.atomic():
        link = (
            ParentLink.objects.select_for_update()
            .filter(
                parent=parent,
                student=child,
                status=ParentLink.Status.APPROVED,
                consent_given_by=parent,
            )
            .first()
        )
        if link is None:
            raise PermissionDenied
        child = User.objects.select_for_update().get(pk=child.pk)
        profile = StudentProfile.objects.select_for_update().get(user=child)
        if profile.date_of_birth is None or profile.age >= 13:
            raise PermissionDenied
        if link.consent_withdrawn_at is not None:
            return link

        cancel_future_lessons_for_user(child)
        child.is_active = False
        child.save(update_fields=("is_active", "updated_at"))
        link.status = ParentLink.Status.ENDED
        link.ended_at = now
        link.consent_withdrawn_at = now
        link.consent_withdrawn_by = parent
        link.save(
            update_fields=(
                "status",
                "ended_at",
                "consent_withdrawn_at",
                "consent_withdrawn_by",
                "updated_at",
            )
        )
        return link


def _serializable(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def _user_export(user):
    data = {
        "account": {
            "email": user.email,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "role": user.role,
            "email_verified_at": _serializable(user.email_verified_at),
            "date_joined": _serializable(user.date_joined),
            "created_at": _serializable(user.created_at),
            "email_notifications_enabled": user.email_notifications_enabled,
        },
        "parent_links": [],
        "lessons": [],
        "tutor_questions": [],
        "reviews": [],
        "comments": [],
        "reactions": [],
        "legal_acceptances": [],
        "contact_enquiries": [],
        "notifications": [],
        "conversations": [],
        "uploads": [],
    }
    if hasattr(user, "student_profile"):
        profile = user.student_profile
        data["student_profile"] = {
            "date_of_birth": _serializable(profile.date_of_birth),
        }
    if hasattr(user, "parent_profile"):
        data["parent_profile"] = {
            "link_code": user.parent_profile.link_code,
        }

    links = ParentLink.objects.filter(Q(parent=user) | Q(student=user)).select_related(
        "parent",
        "student",
    )
    for link in links:
        other_user = link.student if link.parent_id == user.pk else link.parent
        data["parent_links"].append(
            {
                "status": link.status,
                "other_person_role": other_user.role,
                "requested_at": _serializable(link.requested_at),
                "decided_at": _serializable(link.decided_at),
                "ended_at": _serializable(link.ended_at),
                "consent_given_at": _serializable(link.consent_given_at),
                "consent_withdrawn_at": _serializable(link.consent_withdrawn_at),
            }
        )

    lessons = (
        Lesson.objects.filter(
            Q(student=user) | Q(booked_by=user) | Q(tutor__user=user)
        )
        .select_related("student", "tutor__user", "subject", "booked_by")
        .prefetch_related(
            Prefetch(
                "payment_entries",
                queryset=PaymentEntry.objects.select_related("receipt"),
            ),
            "stripe_checkouts",
        )
        .order_by("start_at", "pk")
    )
    for lesson in lessons:
        is_student = lesson.student_id == user.pk
        is_tutor = lesson.tutor.user_id == user.pk
        data["lessons"].append(
            {
                "subject": lesson.subject.name,
                "level": lesson.level,
                "start_at": _serializable(lesson.start_at),
                "duration_minutes": lesson.duration_minutes,
                "price_per_hour": str(lesson.price_per_hour),
                "amount": str(lesson.amount),
                "status": lesson.status,
                "student_name": lesson.student.public_name if is_student else None,
                "tutor_name": lesson.tutor.user.public_name if not is_tutor else None,
                "progress_notes": lesson.progress_notes if is_student else "",
                "homework": lesson.homework if is_student else "",
                "payments": [
                    {
                        "type": entry.type,
                        "amount": str(entry.amount),
                        "method": entry.method,
                        "created_at": _serializable(entry.created_at),
                        "receipt_number": (
                            entry.receipt.receipt_number
                            if entry.type != PaymentEntry.Type.REVERSAL
                            and hasattr(entry, "receipt")
                            else None
                        ),
                    }
                    for entry in lesson.payment_entries.all()
                ],
                "online_payments": [
                    {
                        "amount": str(checkout.amount),
                        "currency": checkout.currency,
                        "status": checkout.status,
                        "refund_required": checkout.refund_required,
                        "created_at": _serializable(checkout.created_at),
                    }
                    for checkout in lesson.stripe_checkouts.all()
                ],
            }
        )

    questions = (
        TutorQuestion.objects.filter(Q(asker=user) | Q(tutor__user=user))
        .select_related("subject", "tutor__user")
        .order_by("-created_at", "-pk")
    )
    for question in questions:
        asked_by_user = question.asker_id == user.pk
        data["tutor_questions"].append(
            {
                "subject": question.subject.name,
                "question": question.question if asked_by_user else "",
                "answer": question.answer,
                "answered_at": _serializable(question.answered_at),
                "hidden": question.hidden,
                "created_at": _serializable(question.created_at),
            }
        )

    for review in (
        Review.objects.filter(reviewer=user)
        .select_related("tutor__user")
        .order_by("-created_at", "-pk")
    ):
        data["reviews"].append(
            {
                "tutor": review.tutor.user.public_name,
                "rating": review.rating,
                "text": review.text,
                "hidden": review.hidden,
                "created_at": _serializable(review.created_at),
                "edited_at": _serializable(review.edited_at),
            }
        )

    for comment in (
        CommunityComment.objects.filter(author=user)
        .select_related(
            "question__subject",
            "review__tutor__user",
        )
        .order_by("created_at", "pk")
    ):
        if comment.question_id:
            target = {
                "type": "tutor_question",
                "subject": comment.question.subject.name,
            }
        else:
            target = {
                "type": "review",
                "tutor": comment.review.tutor.user.public_name,
            }
        data["comments"].append(
            {
                "target": target,
                "subject": (
                    comment.question.subject.name
                    if comment.question_id
                    else None
                ),
                "body": comment.body,
                "deleted": comment.deleted,
                "is_reply": comment.parent_id is not None,
                "created_at": _serializable(comment.created_at),
            }
        )

    for reaction in Reaction.objects.filter(user=user).select_related(
        "target_content_type",
    ):
        data["reactions"].append(
            {
                "target_type": reaction.target_content_type.model,
                "reaction": reaction.reaction,
                "created_at": _serializable(reaction.created_at),
            }
        )

    for acceptance in LegalAcceptance.objects.filter(user=user):
        data["legal_acceptances"].append(
            {
                "terms_version": acceptance.terms_version,
                "privacy_version": acceptance.privacy_version,
                "accepted_at": _serializable(acceptance.accepted_at),
            }
        )

    for notification in Notification.objects.filter(
        recipient=user,
    ).order_by("-created_at", "-pk"):
        data["notifications"].append(
            {
                "type": notification.type,
                "safe_link": notification.safe_link,
                "created_at": _serializable(notification.created_at),
                "read_at": _serializable(notification.read_at),
            }
        )

    conversations = (
        Conversation.objects.filter(
            Q(student=user)
            | Q(tutor__user=user)
            | Q(messages__sender=user)
        )
        .select_related("student", "tutor__user")
        .prefetch_related(
            Prefetch(
                "messages",
                queryset=Message.objects.select_related("sender").order_by(
                    "created_at",
                    "pk",
                ),
            )
        )
        .distinct()
        .order_by("-updated_at", "-pk")
    )
    for conversation in conversations:
        conversation_messages = list(conversation.messages.all())
        if user.role == User.Role.PARENT:
            conversation_messages = [
                message
                for message in conversation_messages
                if message.sender_id == user.pk
            ]
        data["conversations"].append(
            {
                "tutor": conversation.tutor.user.public_name,
                "student": conversation.student.public_name,
                "messages": [
                    {
                        "sender_role": (
                            message.sender.role
                            if message.sender_id
                            else "FORMER_USER"
                        ),
                        "sent_by_user": message.sender_id == user.pk,
                        "body": message.body,
                        "removed": message.removed,
                        "created_at": _serializable(message.created_at),
                    }
                    for message in conversation_messages
                ],
            }
        )

    for enquiry in ContactEnquiry.objects.filter(
        email__iexact=user.email,
    ).order_by("created_at", "pk"):
        data["contact_enquiries"].append(
            {
                "name": enquiry.name,
                "email": enquiry.email,
                "subject": enquiry.subject,
                "message": enquiry.message,
                "created_at": _serializable(enquiry.created_at),
                "handled": enquiry.handled,
            }
        )

    if user.picture:
        data["uploads"].append("uploads/profile-picture")
    try:
        tutor = user.tutor_profile
    except TutorProfile.DoesNotExist:
        tutor = None
    if tutor is not None:
        data["tutor_profile"] = {
            "summary": tutor.summary,
            "about": tutor.about,
            "teaches_online": tutor.teaches_online,
            "teaches_in_person": tutor.teaches_in_person,
            "town": tutor.town,
            "education": [
                {
                    "school_name": item.school_name,
                    "qualification": item.qualification,
                    "start_date": _serializable(item.start_date),
                    "end_date": _serializable(item.end_date),
                }
                for item in Education.objects.filter(tutor=tutor)
            ],
            "subject_offers": [
                {
                    "subject": offer.subject.name,
                    "level": offer.level,
                    "price_per_hour": str(offer.price_per_hour),
                }
                for offer in SubjectOffered.objects.filter(tutor=tutor).select_related(
                    "subject"
                )
            ],
            "qualifications": [],
            "badges": [],
        }
        for qualification in TutorQualification.objects.filter(tutor=tutor).select_related(
            "subject"
        ):
            data["tutor_profile"]["qualifications"].append(
                {
                    "subject": qualification.subject.name,
                    "level": qualification.level,
                    "grade": qualification.grade,
                }
            )
            if qualification.certificate:
                data["uploads"].append(
                    f"uploads/qualification-{qualification.pk}"
                )
        for badge in TutorBadge.objects.filter(tutor=tutor).select_related("badge_type"):
            data["tutor_profile"]["badges"].append(
                {
                    "badge": badge.badge_type.name,
                    "status": badge.status,
                    "tutor_note": badge.tutor_note,
                    "rejection_reason": badge.rejection_reason,
                    "reviewed_at": _serializable(badge.reviewed_at),
                    "expires_on": _serializable(badge.expires_on),
                }
            )
            if badge.evidence:
                data["uploads"].append(f"uploads/badge-evidence-{badge.pk}")

    return data


def _add_upload(archive, archive_name, field_file):
    if not field_file:
        return
    with field_file.open("rb") as uploaded_file:
        archive.writestr(archive_name, uploaded_file.read())


def create_data_export(user, requested_by=None):
    data = _user_export(user)
    user_type = ContentType.objects.get_for_model(User)
    safeguarding_reports = Report.objects.filter(
        category=Report.Category.SAFEGUARDING,
    ).filter(
        Q(reporter=user)
        | Q(target_content_type=user_type, target_object_id=user.pk)
    )
    try:
        tutor = user.tutor_profile
    except TutorProfile.DoesNotExist:
        tutor = None
    if tutor is not None:
        tutor_type = ContentType.objects.get_for_model(TutorProfile)
        safeguarding_reports = safeguarding_reports | Report.objects.filter(
            category=Report.Category.SAFEGUARDING,
            target_content_type=tutor_type,
            target_object_id=tutor.pk,
        )
    safeguarding_flagged = safeguarding_reports.exists()

    output = BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "account-data.json",
            json.dumps(
                {
                    **data,
                    "safeguarding_reports_excluded": safeguarding_flagged,
                    "notice": (
                        "Reports are not included. Safeguarding information "
                        "has been flagged for staff review."
                        if safeguarding_flagged
                        else "Reports are private and are not included."
                    ),
                },
                indent=2,
                ensure_ascii=False,
            ),
        )
        if user.picture:
            _add_upload(archive, "uploads/profile-picture", user.picture)
        try:
            tutor = user.tutor_profile
        except TutorProfile.DoesNotExist:
            tutor = None
        if tutor is not None:
            for qualification in TutorQualification.objects.filter(tutor=tutor):
                if qualification.certificate:
                    extension = PurePosixPath(qualification.certificate.name).suffix
                    _add_upload(
                        archive,
                        f"uploads/qualification-{qualification.pk}{extension}",
                        qualification.certificate,
                    )
            for badge in TutorBadge.objects.filter(tutor=tutor):
                if badge.evidence:
                    extension = PurePosixPath(badge.evidence.name).suffix
                    _add_upload(
                        archive,
                        f"uploads/badge-evidence-{badge.pk}{extension}",
                        badge.evidence,
                    )
    DataExportAudit.objects.create(
        user=user,
        requested_by=requested_by or user,
        safeguarding_data_flagged=safeguarding_flagged,
    )
    return output.getvalue()


def create_deletion_request(user, requested_by=None):
    return DeletionRequest.objects.create(
        user=user,
        requested_by=requested_by or user,
    )


def _delete_legacy_picture_on_commit(name):
    media_root = Path(settings.MEDIA_ROOT).resolve()
    legacy_path = (media_root / name).resolve()
    if media_root in legacy_path.parents and legacy_path.is_file():
        transaction.on_commit(lambda path=legacy_path: path.unlink(missing_ok=True))


def _anonymize_user(user):
    now = timezone.now()
    old_picture = user.picture
    old_picture_name = old_picture.name if old_picture else ""
    old_picture_storage = old_picture.storage if old_picture else None

    ParentLink.objects.filter(
        Q(parent=user) | Q(student=user),
        status=ParentLink.Status.APPROVED,
    ).update(status=ParentLink.Status.ENDED, ended_at=now, updated_at=now)
    ParentLink.objects.filter(
        Q(consent_given_by=user) | Q(consent_withdrawn_by=user),
    ).update(consent_given_by=None, consent_withdrawn_by=None, updated_at=now)
    Report.objects.filter(reporter=user).update(reporter=None)
    Report.objects.filter(handled_by=user).update(handled_by=None)
    Notification.objects.filter(recipient=user).delete()
    Message.objects.filter(sender=user).update(
        sender=None,
        body="",
        removed=True,
        updated_at=now,
    )
    ContactEnquiry.objects.filter(email__iexact=user.email).delete()
    LegalAcceptance.objects.filter(Q(user=user) | Q(accepted_by=user)).update(
        user=None,
        accepted_by=None,
    )
    DataExportAudit.objects.filter(Q(user=user) | Q(requested_by=user)).update(
        user=None,
        requested_by=None,
    )
    DeletionRequest.objects.filter(Q(user=user) | Q(requested_by=user)).update(
        user=None,
        requested_by=None,
    )

    if hasattr(user, "student_profile"):
        profile = user.student_profile
        profile.date_of_birth = None
        profile.uuid = uuid.uuid4()
        profile.save(update_fields=("date_of_birth", "uuid", "updated_at"))
    if hasattr(user, "parent_profile"):
        parent_profile = user.parent_profile
        parent_profile.link_code = generate_parent_link_code()
        parent_profile.save(update_fields=("link_code", "updated_at"))

    TutorQuestion.objects.filter(asker=user).update(
        asker=None,
        question="[Question removed after account deletion.]",
        answer="",
        answered_at=None,
        hidden=True,
    )
    Review.objects.filter(reviewer=user).update(
        reviewer=None,
        hidden=True,
        text="[Review removed after account deletion.]",
        updated_at=now,
    )
    TutorQuestion.objects.filter(tutor__user=user).update(
        answer="",
        answered_at=None,
        hidden=True,
    )
    Reaction.objects.filter(user=user).delete()
    for comment in CommunityComment.objects.filter(author=user).annotate(
        has_replies=Exists(
            CommunityComment.objects.filter(parent_id=OuterRef("pk"))
        ),
    ):
        comment.reactions.all().delete()
        if comment.has_replies:
            comment.author = None
            comment.body = ""
            comment.deleted = True
            comment.save(
                update_fields=("author", "body", "deleted", "updated_at")
            )
        else:
            comment.delete()

    try:
        tutor = user.tutor_profile
    except TutorProfile.DoesNotExist:
        tutor = None
    if tutor is not None:
        Favourite.objects.filter(Q(user=user) | Q(tutor=tutor)).delete()
        Review.objects.filter(tutor=tutor).update(hidden=True, updated_at=now)
        tutor.education.all().delete()
        TutorQualification.objects.filter(tutor=tutor).delete()
        SubjectOffered.objects.filter(tutor=tutor).delete()
        tutor.teaching_features.clear()
        tutor.public_id = uuid.uuid4()
        tutor.summary = ""
        tutor.about = ""
        tutor.town = ""
        tutor.teaches_online = False
        tutor.teaches_in_person = False
        tutor.is_published = False
        tutor.is_hidden = True
        tutor.save(
            update_fields=(
                "public_id",
                "summary",
                "about",
                "town",
                "teaches_online",
                "teaches_in_person",
                "is_published",
                "is_hidden",
                "updated_at",
            )
        )
        for badge in TutorBadge.objects.filter(tutor=tutor):
            badge.evidence = None
            badge.tutor_note = ""
            badge.rejection_reason = ""
            badge.save(
                update_fields=(
                    "evidence",
                    "tutor_note",
                    "rejection_reason",
                    "updated_at",
                )
            )

    user.picture = None
    user.email = f"deleted+{uuid.uuid4().hex}@invalid.invalid"
    user.first_name = "Deleted"
    user.last_name = "Account"
    user.email_verified_at = None
    user.email_verification_sent_at = None
    user.last_login = None
    user.is_active = False
    user.is_staff = False
    user.is_superuser = False
    user.set_unusable_password()
    user.groups.clear()
    user.user_permissions.clear()
    user.save(
        update_fields=(
            "picture",
            "email",
            "first_name",
            "last_name",
            "email_verified_at",
            "email_verification_sent_at",
            "last_login",
            "is_active",
            "is_staff",
            "is_superuser",
            "password",
            "updated_at",
        )
    )
    if old_picture_name:
        transaction.on_commit(
            lambda storage=old_picture_storage, name=old_picture_name: storage.delete(name)
        )
        _delete_legacy_picture_on_commit(old_picture_name)


def review_deletion_request(request_id, reviewer, decision, review_note=""):
    if (
        not reviewer.is_active
        or not reviewer.is_staff
        or not reviewer.has_perm("accounts.approve_deletionrequest")
    ):
        raise PermissionDenied
    if decision not in {
        DeletionRequest.Status.APPROVED,
        DeletionRequest.Status.REJECTED,
    }:
        raise ValueError("Choose an allowed deletion request decision.")

    with transaction.atomic():
        deletion_request = DeletionRequest.objects.select_for_update().get(
            pk=request_id,
        )
        if deletion_request.status != DeletionRequest.Status.PENDING:
            return deletion_request
        subject = deletion_request.user
        if subject is None:
            raise PermissionDenied
        if subject.pk == reviewer.pk:
            raise PermissionDenied
        if decision == DeletionRequest.Status.APPROVED:
            from bookings.services import cancel_future_lessons_for_user

            cancel_future_lessons_for_user(subject)
            _anonymize_user(subject)
            deletion_request.user = None
            deletion_request.requested_by = None
        deletion_request.status = decision
        deletion_request.reviewed_by = reviewer
        deletion_request.reviewed_at = timezone.now()
        deletion_request.review_note = review_note.strip()
        deletion_request.save(
            update_fields=(
                "user",
                "requested_by",
                "status",
                "reviewed_by",
                "reviewed_at",
                "review_note",
                "updated_at",
            )
        )
        return deletion_request
