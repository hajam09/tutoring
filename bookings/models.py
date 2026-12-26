from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from accounts.models import BaseModel
from tutors.models import (
    Subject,
    TeachingLevel,
    TutorProfile,
    validate_public_tutor_text,
)


class Lesson(BaseModel):
    class Status(models.TextChoices):
        REQUESTED = "REQUESTED", _("Requested")
        CONFIRMED = "CONFIRMED", _("Confirmed")
        DECLINED = "DECLINED", _("Declined")
        CANCELLED = "CANCELLED", _("Cancelled")
        COMPLETED = "COMPLETED", _("Completed")
        NO_SHOW = "NO_SHOW", _("No show")

    tutor = models.ForeignKey(
        TutorProfile,
        on_delete=models.PROTECT,
        related_name="lessons",
    )
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="lessons_as_student",
    )
    booked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="lessons_booked",
    )
    subject = models.ForeignKey(
        Subject,
        on_delete=models.PROTECT,
        related_name="lessons",
    )
    level = models.CharField(max_length=16, choices=TeachingLevel.choices)
    start_at = models.DateTimeField()
    duration_minutes = models.PositiveSmallIntegerField()
    price_per_hour = models.DecimalField(max_digits=5, decimal_places=2)
    amount = models.DecimalField(max_digits=7, decimal_places=2)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.REQUESTED,
    )
    responded_at = models.DateTimeField(blank=True, null=True)
    decline_reason = models.CharField(
        max_length=500,
        blank=True,
        default="",
        validators=[validate_public_tutor_text],
    )
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="cancelled_lessons",
        blank=True,
        null=True,
    )
    cancelled_at = models.DateTimeField(blank=True, null=True)
    cancellation_reason = models.CharField(
        max_length=500,
        blank=True,
        default="",
        validators=[validate_public_tutor_text],
    )
    cancellation_is_late = models.BooleanField(default=False)
    is_system_cancellation = models.BooleanField(default=False)
    outcome_at = models.DateTimeField(blank=True, null=True)
    outcome_changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="changed_lesson_outcomes",
        blank=True,
        null=True,
    )
    outcome_changed_at = models.DateTimeField(blank=True, null=True)
    progress_notes = models.CharField(
        max_length=2000,
        blank=True,
        default="",
        validators=[validate_public_tutor_text],
    )
    homework = models.CharField(
        max_length=2000,
        blank=True,
        default="",
        validators=[validate_public_tutor_text],
    )
    notes_updated_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ("start_at", "pk")
        constraints = [
            models.UniqueConstraint(
                fields=("student", "tutor", "start_at"),
                name="unique_student_tutor_lesson_start",
            ),
            models.CheckConstraint(
                condition=Q(duration_minutes__in=(30, 60, 90, 120, 150, 180)),
                name="lesson_duration_between_30_180_in_30_min_steps",
            ),
            models.CheckConstraint(
                condition=Q(price_per_hour__gte=1)
                & Q(price_per_hour__lte=500),
                name="lesson_price_between_1_and_500",
            ),
            models.CheckConstraint(
                condition=Q(amount__gte=0),
                name="lesson_amount_non_negative",
            ),
        ]

    def __str__(self):
        return f"{self.subject} lesson for {self.student} with {self.tutor}"


class RescheduleRequest(BaseModel):
    class Status(models.TextChoices):
        PENDING = "PENDING", _("Pending")
        ACCEPTED = "ACCEPTED", _("Accepted")
        DECLINED = "DECLINED", _("Declined")
        WITHDRAWN = "WITHDRAWN", _("Withdrawn")
        CANCELLED = "CANCELLED", _("Cancelled")

    lesson = models.ForeignKey(
        Lesson,
        on_delete=models.CASCADE,
        related_name="reschedule_requests",
    )
    new_start_at = models.DateTimeField()
    reason = models.CharField(
        max_length=500,
        validators=[validate_public_tutor_text],
    )
    proposed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="proposed_reschedules",
    )
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.PENDING,
    )
    responded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="decided_reschedules",
        blank=True,
        null=True,
    )
    responded_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ("created_at", "pk")
        constraints = [
            models.UniqueConstraint(
                fields=("lesson",),
                condition=Q(status="PENDING"),
                name="unique_pending_reschedule_per_lesson",
            ),
        ]
