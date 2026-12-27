from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _


class Notification(models.Model):
    class Type(models.TextChoices):
        PARENT_LINK_REQUESTED = "PARENT_LINK_REQUESTED", _("Parent link requested")
        PARENT_LINK_DECIDED = "PARENT_LINK_DECIDED", _("Parent link decided")
        PARENT_LINK_LAPSED = "PARENT_LINK_LAPSED", _("Parent link ended")
        LESSON_REQUESTED = "LESSON_REQUESTED", _("Lesson requested")
        LESSON_DECIDED = "LESSON_DECIDED", _("Lesson request decided")
        LESSON_CANCELLED = "LESSON_CANCELLED", _("Lesson cancelled")
        RESCHEDULE_REQUESTED = "RESCHEDULE_REQUESTED", _("Reschedule requested")
        RESCHEDULE_DECIDED = "RESCHEDULE_DECIDED", _("Reschedule decided")
        PAYMENT_RECEIVED = "PAYMENT_RECEIVED", _("Payment recorded")
        PAYMENT_REFUNDED = "PAYMENT_REFUNDED", _("Payment refunded")
        QUESTION_ANSWERED = "QUESTION_ANSWERED", _("Question answered")
        LESSON_REMINDER = "LESSON_REMINDER", _("Lesson reminder")
        CONTACT_ENQUIRY = "CONTACT_ENQUIRY", _("Contact enquiry received")
        SAFEGUARDING_REPORT = "SAFEGUARDING_REPORT", _("Safeguarding report received")
        NEW_MESSAGE = "NEW_MESSAGE", _("New message")

    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    type = models.CharField(max_length=32, choices=Type.choices)
    safe_link = models.CharField(max_length=512)
    dedupe_key = models.CharField(
        max_length=200,
        unique=True,
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        indexes = [
            models.Index(
                fields=("recipient", "read_at", "-created_at"),
                name="notification_inbox_lookup",
            ),
        ]

    @staticmethod
    def is_safe_local_link(value):
        if not value or not value.startswith("/") or value.startswith("//"):
            return False
        parsed = urlsplit(value)
        return (
            not parsed.scheme
            and not parsed.netloc
            and not parsed.query
            and not parsed.fragment
            and "\\" not in value
            and "\r" not in value
            and "\n" not in value
        )

    def clean(self):
        super().clean()
        if not self.is_safe_local_link(self.safe_link):
            raise ValidationError(
                {"safe_link": _("Notifications must link to a safe local page.")}
            )

    def save(self, *args, **kwargs):
        self.full_clean(validate_unique=False, validate_constraints=False)
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.get_type_display()} for user {self.recipient_id}"
