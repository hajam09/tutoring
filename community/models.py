from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _


class ImmutableAuditQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError("Moderation audit entries cannot be edited.")

    def delete(self):
        raise ValidationError("Moderation audit entries cannot be deleted.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValidationError("Moderation audit entries cannot be edited.")


class Report(models.Model):
    class Category(models.TextChoices):
        SAFEGUARDING = "SAFEGUARDING", _("Safeguarding")
        SAFETY = "SAFETY", _("Safety")
        CONDUCT = "CONDUCT", _("Conduct")
        OTHER = "OTHER", _("Other")

    class Status(models.TextChoices):
        OPEN = "OPEN", _("Open")
        REVIEWING = "REVIEWING", _("Reviewing")
        RESOLVED = "RESOLVED", _("Resolved")
        DISMISSED = "DISMISSED", _("Dismissed")

    reporter = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="submitted_reports",
        null=True,
        blank=True,
    )
    target_content_type = models.ForeignKey(
        ContentType,
        on_delete=models.PROTECT,
        related_name="community_reports",
    )
    target_object_id = models.PositiveBigIntegerField()
    target = GenericForeignKey("target_content_type", "target_object_id")
    category = models.CharField(max_length=16, choices=Category.choices)
    details = models.TextField(max_length=3000)
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.OPEN,
    )
    handled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="handled_reports",
        null=True,
        blank=True,
    )
    notes = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("created_at", "pk")
        permissions = [
            ("review_reports", "Can review private reports"),
        ]
        indexes = [
            models.Index(
                fields=("reporter", "created_at"),
                name="report_rate_limit_lookup",
            ),
            models.Index(
                fields=("category", "status", "created_at"),
                name="report_review_queue",
            ),
        ]

    def __str__(self):
        return f"{self.get_category_display()} report #{self.pk}"


class ModerationAuditEntry(models.Model):
    objects = ImmutableAuditQuerySet.as_manager()

    class Action(models.TextChoices):
        PROFILE_HIDDEN = "PROFILE_HIDDEN", _("Tutor profile hidden")
        ACCOUNT_SUSPENDED = "ACCOUNT_SUSPENDED", _("Account suspended")
        ACCOUNT_RESTORED = "ACCOUNT_RESTORED", _("Account restored")

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="moderation_actions",
    )
    target_content_type = models.ForeignKey(
        ContentType,
        on_delete=models.PROTECT,
        related_name="moderation_audit_entries",
    )
    target_object_id = models.PositiveBigIntegerField()
    target = GenericForeignKey("target_content_type", "target_object_id")
    action = models.CharField(max_length=24, choices=Action.choices)
    reason = models.CharField(max_length=1000)
    was_active = models.BooleanField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        permissions = [
            ("moderate_accounts", "Can hide tutor profiles and moderate accounts"),
        ]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Moderation audit entries cannot be edited.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Moderation audit entries cannot be deleted.")

    def __str__(self):
        return f"{self.get_action_display()} #{self.pk}"
