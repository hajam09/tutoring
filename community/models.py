from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _

from accounts.models import BaseModel
from tutors.models import Subject, TutorProfile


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


class Conversation(BaseModel):
    tutor = models.ForeignKey(
        TutorProfile,
        on_delete=models.PROTECT,
        related_name="message_conversations",
    )
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="message_conversations",
    )

    class Meta:
        ordering = ("-updated_at", "-pk")
        constraints = [
            models.UniqueConstraint(
                fields=("tutor", "student"),
                name="unique_tutor_student_conversation",
            ),
        ]
        indexes = [
            models.Index(
                fields=("student", "-updated_at"),
                name="conversation_student_recent",
            ),
            models.Index(
                fields=("tutor", "-updated_at"),
                name="conversation_tutor_recent",
            ),
        ]

    def __str__(self):
        return f"Conversation #{self.pk}"


class Message(BaseModel):
    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name="messages",
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sent_messages",
    )
    body = models.TextField(max_length=2000, blank=True)
    removed = models.BooleanField(default=False)

    class Meta:
        ordering = ("created_at", "pk")
        indexes = [
            models.Index(
                fields=("conversation", "created_at"),
                name="conversation_message_order",
            ),
        ]

    def clean(self):
        super().clean()
        if self.body and not self.removed:
            from tutors.models import validate_public_tutor_text

            validate_public_tutor_text(self.body)
        elif not self.body and not self.removed:
            raise ValidationError({"body": _("Message text is required.")})

    def __str__(self):
        return f"Message #{self.pk}"


class StaffConversationAccessAudit(models.Model):
    objects = ImmutableAuditQuerySet.as_manager()

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="conversation_access_audits",
    )
    report = models.ForeignKey(
        Report,
        on_delete=models.PROTECT,
        related_name="conversation_access_audits",
    )
    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.PROTECT,
        related_name="staff_access_audits",
    )
    accessed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-accessed_at", "-pk")
        indexes = [
            models.Index(
                fields=("conversation", "accessed_at"),
                name="conversation_staff_audit",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Conversation access audits cannot be edited.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Conversation access audits cannot be deleted.")

    def __str__(self):
        return f"Conversation access audit #{self.pk}"


class ContactEnquiry(models.Model):
    name = models.CharField(max_length=120)
    email = models.EmailField(max_length=254)
    subject = models.CharField(max_length=200)
    message = models.TextField(max_length=3000)
    created_at = models.DateTimeField(auto_now_add=True)
    handled = models.BooleanField(default=False)
    handled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="handled_contact_enquiries",
    )
    handled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("handled", "created_at", "pk")
        permissions = [
            ("review_contactenquiry", "Can review contact enquiries"),
        ]

    def __str__(self):
        return f"Contact enquiry #{self.pk}: {self.subject}"


class SubmissionRateLimit(models.Model):
    scope = models.CharField(max_length=32)
    key_hash = models.CharField(max_length=64)
    bucket_start = models.DateTimeField()
    count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("scope", "key_hash", "bucket_start"),
                name="unique_submission_rate_bucket",
            )
        ]


class TutorQuestion(BaseModel):
    reactions = GenericRelation(
        "community.Reaction",
        content_type_field="target_content_type",
        object_id_field="target_object_id",
        related_query_name="tutor_question",
    )
    tutor = models.ForeignKey(
        TutorProfile,
        on_delete=models.CASCADE,
        related_name="community_questions",
    )
    asker = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tutor_questions",
    )
    subject = models.ForeignKey(
        Subject,
        on_delete=models.PROTECT,
        related_name="tutor_questions",
    )
    question = models.TextField(max_length=3000)
    answer = models.TextField(max_length=3000, blank=True)
    answered_at = models.DateTimeField(null=True, blank=True)
    hidden = models.BooleanField(default=False)

    class Meta:
        ordering = ("-created_at", "-pk")
        indexes = [
            models.Index(
                fields=("tutor", "hidden", "created_at"),
                name="tutor_question_visibility",
            ),
        ]

    def __str__(self):
        return f"Question #{self.pk} for tutor {self.tutor_id}"


class Review(BaseModel):
    reactions = GenericRelation(
        "community.Reaction",
        content_type_field="target_content_type",
        object_id_field="target_object_id",
        related_query_name="review",
    )
    tutor = models.ForeignKey(
        TutorProfile,
        on_delete=models.CASCADE,
        related_name="reviews",
    )
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tutor_reviews",
    )
    rating = models.PositiveSmallIntegerField()
    text = models.TextField(max_length=2000)
    hidden = models.BooleanField(default=False)
    edited_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        constraints = [
            models.UniqueConstraint(
                fields=("tutor", "reviewer"),
                name="unique_tutor_reviewer_review",
            ),
            models.CheckConstraint(
                condition=models.Q(rating__gte=1, rating__lte=5),
                name="review_rating_between_1_and_5",
            ),
        ]
        indexes = [
            models.Index(
                fields=("tutor", "hidden", "created_at"),
                name="review_public_list",
            ),
        ]

    def __str__(self):
        return f"Review #{self.pk} for tutor {self.tutor_id}"


class CommunityComment(BaseModel):
    reactions = GenericRelation(
        "community.Reaction",
        content_type_field="target_content_type",
        object_id_field="target_object_id",
        related_query_name="community_comment",
    )
    question = models.ForeignKey(
        TutorQuestion,
        on_delete=models.CASCADE,
        related_name="comments",
        null=True,
        blank=True,
    )
    review = models.ForeignKey(
        Review,
        on_delete=models.CASCADE,
        related_name="comments",
        null=True,
        blank=True,
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="community_comments",
    )
    parent = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="replies",
    )
    body = models.TextField(max_length=2000)
    hidden = models.BooleanField(default=False)
    deleted = models.BooleanField(default=False)

    class Meta:
        ordering = ("created_at", "pk")
        indexes = [
            models.Index(
                fields=("question", "parent", "created_at"),
                name="community_comment_thread",
            ),
            models.Index(
                fields=("review", "parent", "created_at"),
                name="community_review_thread",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(question__isnull=False, review__isnull=True)
                    | models.Q(question__isnull=True, review__isnull=False)
                ),
                name="comment_has_one_target",
            ),
        ]

    def clean(self):
        super().clean()
        if (self.question_id is None) == (self.review_id is None):
            raise ValidationError("A comment must target exactly one content item.")
        if self.parent_id and self.parent.parent_id:
            raise ValidationError("Replies cannot have replies.")
        if self.parent_id and (
            self.parent.question_id != self.question_id
            or self.parent.review_id != self.review_id
        ):
            raise ValidationError("A reply must belong to its parent's content item.")

    @property
    def tutor_profile(self):
        if self.question_id:
            return self.question.tutor
        return self.review.tutor

    def __str__(self):
        target = (
            f"question {self.question_id}"
            if self.question_id
            else f"review {self.review_id}"
        )
        return f"Comment #{self.pk} on {target}"


class Reaction(models.Model):
    class Kind(models.TextChoices):
        LIKE = "LIKE", _("Like")
        DISLIKE = "DISLIKE", _("Dislike")

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="community_reactions",
    )
    target_content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        related_name="community_reactions",
    )
    target_object_id = models.PositiveBigIntegerField()
    target = GenericForeignKey("target_content_type", "target_object_id")
    reaction = models.CharField(max_length=8, choices=Kind.choices)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("user", "target_content_type", "target_object_id"),
                name="unique_user_reaction_per_target",
            )
        ]
        indexes = [
            models.Index(
                fields=("target_content_type", "target_object_id", "reaction"),
                name="reaction_target_counts",
            ),
        ]

    def __str__(self):
        return f"{self.get_reaction_display()} by {self.user_id}"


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
