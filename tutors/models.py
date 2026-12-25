import re
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from accounts.models import BaseModel


EMAIL_PATTERN = re.compile(
    r"\b[\w.!#$%&'*+/=?^`{|}~-]+@[\w-]+(?:\.[\w-]+)+\b",
    re.IGNORECASE,
)
LINK_PATTERN = re.compile(
    r"\b(?:https?://|ftp://|www\.)\S+|"
    r"\b(?:[\w-]+\.)+(?:com|org|net|edu|gov|uk|co\.uk|ac\.uk|io|me|info|biz)\b",
    re.IGNORECASE,
)
PHONE_PATTERN = re.compile(r"(?<!\w)\+?\d[\d\s().-]{5,}\d(?!\w)")


def validate_public_tutor_text(value):
    if EMAIL_PATTERN.search(value) or LINK_PATTERN.search(value):
        raise ValidationError(
            _("Do not include email addresses, phone numbers or links.")
        )
    if any(
        sum(character.isdigit() for character in match.group()) >= 7
        for match in PHONE_PATTERN.finditer(value)
    ):
        raise ValidationError(
            _("Do not include email addresses, phone numbers or links.")
        )


class TeachingFeature(models.Model):
    name = models.CharField(max_length=100, unique=True)
    active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class TutorProfile(BaseModel):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="tutor_profile",
    )
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    summary = models.CharField(
        max_length=256,
        blank=True,
        default="",
        validators=[validate_public_tutor_text],
    )
    about = models.TextField(
        max_length=5000,
        blank=True,
        default="",
        validators=[validate_public_tutor_text],
    )
    teaches_online = models.BooleanField(default=False)
    teaches_in_person = models.BooleanField(default=False)
    town = models.CharField(max_length=128, blank=True, default="")
    is_published = models.BooleanField(default=False)
    confirmed_adult_at = models.DateTimeField(null=True, blank=True)
    teaching_features = models.ManyToManyField(
        TeachingFeature,
        blank=True,
        related_name="tutor_profiles",
    )

    class Meta:
        db_table = "accounts_tutorprofile"


class Education(BaseModel):
    tutor = models.ForeignKey(
        TutorProfile,
        on_delete=models.CASCADE,
        related_name="education",
    )
    school_name = models.CharField(
        max_length=256,
        validators=[validate_public_tutor_text],
    )
    qualification = models.CharField(
        max_length=256,
        validators=[validate_public_tutor_text],
    )
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ("-start_date", "-pk")
        constraints = [
            models.CheckConstraint(
                condition=Q(end_date__isnull=True) | Q(end_date__gte=F("start_date")),
                name="education_end_date_on_or_after_start_date",
            ),
        ]

    def clean(self):
        super().clean()
        if self.end_date is not None and self.start_date is not None:
            if self.end_date < self.start_date:
                raise ValidationError(
                    {"end_date": _("End date cannot be before start date.")}
                )
        if self.start_date is not None and self.start_date > timezone.localdate():
            raise ValidationError(
                {"start_date": _("Start date cannot be in the future.")}
            )

    def __str__(self):
        return f"{self.qualification} - {self.school_name}"
