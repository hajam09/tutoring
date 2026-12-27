import logging
import smtplib
from functools import partial

from django.conf import settings
from django.core.mail import EmailMessage
from django.db import transaction
from django.urls import reverse

from accounts.models import ParentLink, User
from accounts.services import get_approved_children

from .models import Notification

logger = logging.getLogger(__name__)

ALWAYS_EMAIL_TYPES = {
    Notification.Type.PARENT_LINK_REQUESTED,
    Notification.Type.PARENT_LINK_DECIDED,
    Notification.Type.PARENT_LINK_LAPSED,
    Notification.Type.LESSON_CANCELLED,
    Notification.Type.CONTACT_ENQUIRY,
    Notification.Type.SAFEGUARDING_REPORT,
}


def _deliver_notification(
    *,
    recipient_id,
    notification_type,
    safe_link,
    dedupe_key,
):
    notification, created = Notification.objects.get_or_create(
        dedupe_key=dedupe_key,
        defaults={
            "recipient_id": recipient_id,
            "type": notification_type,
            "safe_link": safe_link,
        },
    )
    if not created:
        return notification

    recipient = User.objects.filter(pk=recipient_id).first()
    if recipient is None or not recipient.email:
        return notification
    if (
        notification_type not in ALWAYS_EMAIL_TYPES
        and not recipient.email_notifications_enabled
    ):
        return notification

    try:
        inbox_url = f"{settings.SITE_URL}{reverse('notifications:list')}"
        message = EmailMessage(
            subject=f"Tutoring account update: {notification.get_type_display()}",
            body=(
                "You have a notification in your tutoring account. "
                f"Sign in to view it: {inbox_url}"
            ),
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[recipient.email],
        )
        sent_count = message.send(fail_silently=True)
    except (OSError, ValueError, smtplib.SMTPException):
        logger.warning(
            "Notification email could not be sent (notification=%s).",
            notification.pk,
        )
    else:
        if sent_count != 1:
            logger.warning(
                "Notification email could not be sent (notification=%s).",
                notification.pk,
            )
    return notification


def notify_users(
    *,
    recipients,
    notification_type,
    safe_link,
    dedupe_key,
):
    if notification_type not in Notification.Type.values:
        raise ValueError("Choose a valid notification type.")
    if not Notification.is_safe_local_link(safe_link):
        raise ValueError("Notifications require a safe local link.")
    if not dedupe_key or len(dedupe_key) > 160:
        raise ValueError("A unique notification event key is required.")

    unique_recipients = {
        recipient.pk: recipient
        for recipient in recipients
        if recipient is not None and recipient.pk is not None
    }
    for recipient_id in unique_recipients:
        transaction.on_commit(
            partial(
                _deliver_notification,
                recipient_id=recipient_id,
                notification_type=notification_type,
                safe_link=safe_link,
                dedupe_key=f"{dedupe_key}:{recipient_id}",
            )
        )


def current_parent_recipients(student):
    if student.role != User.Role.STUDENT or not student.student_profile.is_minor:
        return []
    return list(
        User.objects.filter(
            child_links__student=student,
            child_links__status=ParentLink.Status.APPROVED,
            role=User.Role.PARENT,
            is_active=True,
            email_verified_at__isnull=False,
        )
        .distinct()
        .order_by("pk")
    )


def student_event_recipients(student, *recipients):
    deduplicated = {
        recipient.pk: recipient
        for recipient in (*recipients, student, *current_parent_recipients(student))
        if recipient is not None and recipient.pk is not None
    }
    return list(deduplicated.values())


def lesson_event_recipients(lesson, *, exclude=()):
    recipients = [lesson.tutor.user, lesson.student]
    if lesson.student.student_profile.is_minor:
        recipients.extend(current_parent_recipients(lesson.student))
    elif (
        lesson.booked_by.role == User.Role.PARENT
        and get_approved_children(lesson.booked_by)
        .filter(pk=lesson.student_id)
        .exists()
    ):
        recipients.append(lesson.booked_by)
    excluded_ids = {user.pk for user in exclude if user is not None}
    return list(
        {
            user.pk: user
            for user in recipients
            if user is not None and user.pk not in excluded_ids
        }.values()
    )
