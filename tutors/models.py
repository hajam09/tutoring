import re
import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from accounts.models import BaseModel
from .private_files import (
    MAX_PRIVATE_FILE_SIZE,
    private_file_extension,
    private_file_upload_to,
    validate_private_file,
)
from .storage import PrivateCertificateStorage


MAX_CERTIFICATE_SIZE = MAX_PRIVATE_FILE_SIZE


def certificate_extension(uploaded_file):
    return private_file_extension(uploaded_file)


def validate_certificate_file(uploaded_file):
    return validate_private_file(uploaded_file)


def certificate_upload_to(instance, filename):
    return private_file_upload_to(instance.certificate, "tutor_certificates")


def badge_evidence_upload_to(instance, filename):
    return private_file_upload_to(instance.evidence, "tutor_badge_evidence")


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


class Subject(models.Model):
    name = models.CharField(max_length=100)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ("name",)
        constraints = [
            models.UniqueConstraint(
                Lower("name"),
                name="unique_subject_name_case_insensitive",
            ),
        ]

    def __str__(self):
        return self.name


class TutorProfileQuerySet(models.QuerySet):
    def publicly_visible(self):
        return self.filter(
            Q(user__email_verified_at__isnull=False)
            | Q(user__is_superuser=True),
            is_published=True,
            is_hidden=False,
            user__role="TUTOR",
            user__is_active=True,
        )


class TutorProfile(BaseModel):
    objects = TutorProfileQuerySet.as_manager()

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
    is_hidden = models.BooleanField(default=False)
    confirmed_adult_at = models.DateTimeField(null=True, blank=True)
    teaching_features = models.ManyToManyField(
        TeachingFeature,
        blank=True,
        related_name="tutor_profiles",
    )

    class Meta:
        db_table = "accounts_tutorprofile"


class Favourite(BaseModel):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="tutor_favourites",
    )
    tutor = models.ForeignKey(
        TutorProfile,
        on_delete=models.CASCADE,
        related_name="favourites",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("user", "tutor"),
                name="unique_user_tutor_favourite",
            ),
        ]

    def __str__(self):
        return f"{self.user} favours {self.tutor}"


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


class TutorQualification(BaseModel):
    private_file_field = "certificate"

    class Level(models.TextChoices):
        DOCTORATE = "doctorate", _("Doctorate")
        MASTER_DEGREE = "master_degree", _("Master's degree")
        BACHELOR_DEGREE = "bachelor_degree", _("Bachelor's degree")
        FOUNDATION_DEGREE = "foundation_degree", _("Foundation degree")
        DIPLOMA = "diploma", _("Diploma")
        IB = "ib", _("International Baccalaureate")
        A_LEVEL = "a_level", _("A level")
        GCSE = "gcse", _("GCSE")
        OTHER = "other", _("Other")

    tutor = models.ForeignKey(
        TutorProfile,
        on_delete=models.CASCADE,
        related_name="qualifications",
    )
    subject = models.ForeignKey(
        Subject,
        on_delete=models.PROTECT,
        related_name="tutor_qualifications",
    )
    level = models.CharField(max_length=20, choices=Level.choices)
    grade = models.CharField(max_length=16, blank=True, default="")
    certificate = models.FileField(
        upload_to=certificate_upload_to,
        storage=PrivateCertificateStorage(),
        validators=[validate_certificate_file],
        blank=True,
        null=True,
    )

    class Meta:
        ordering = ("subject__name", "level", "pk")

    def __str__(self):
        return f"{self.get_level_display()} in {self.subject}"


class BadgeType(models.Model):
    code = models.CharField(max_length=32, unique=True)
    name = models.CharField(max_length=128)
    description = models.TextField()
    evidence_guidance = models.TextField()
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ("name", "pk")

    def __str__(self):
        return self.name


class TutorBadge(BaseModel):
    private_file_field = "evidence"

    class Status(models.TextChoices):
        PENDING = "PENDING", _("Pending")
        APPROVED = "APPROVED", _("Approved")
        REJECTED = "REJECTED", _("Rejected")
        EXPIRED = "EXPIRED", _("Expired")

    tutor = models.ForeignKey(
        TutorProfile,
        on_delete=models.CASCADE,
        related_name="badges",
    )
    badge_type = models.ForeignKey(
        BadgeType,
        on_delete=models.PROTECT,
        related_name="applications",
    )
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
    )
    evidence = models.FileField(
        upload_to=badge_evidence_upload_to,
        storage=PrivateCertificateStorage(),
        validators=[validate_private_file],
        blank=True,
        null=True,
    )
    tutor_note = models.TextField(blank=True, default="")
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="reviewed_tutor_badges",
        blank=True,
        null=True,
    )
    reviewed_at = models.DateTimeField(blank=True, null=True)
    expires_on = models.DateField(blank=True, null=True)
    rejection_reason = models.TextField(blank=True, default="")
    certificate_issued_on = models.DateField(blank=True, null=True)
    certificate_original_seen = models.BooleanField(default=False)
    certificate_name_matches_identity = models.BooleanField(default=False)
    children_barred_list_included = models.BooleanField(default=False)

    class Meta:
        ordering = ("-created_at", "-pk")
        permissions = [
            ("review_badges", "Can review tutor badges"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=("tutor", "badge_type"),
                condition=Q(status="PENDING"),
                name="unique_pending_tutor_badge_application",
            ),
        ]

    def __str__(self):
        return f"{self.tutor} - {self.badge_type}"


class TutorBadgeAudit(models.Model):
    tutor_badge = models.ForeignKey(
        TutorBadge,
        on_delete=models.SET_NULL,
        related_name="audit_entries",
        blank=True,
        null=True,
    )
    application_id = models.BigIntegerField()
    tutor_profile_id = models.BigIntegerField()
    badge_code = models.CharField(max_length=32)
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="tutor_badge_audit_entries",
        blank=True,
        null=True,
    )
    previous_status = models.CharField(max_length=16)
    new_status = models.CharField(max_length=16)
    reason = models.TextField(blank=True, default="")
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at", "pk")

    def __str__(self):
        return f"{self.tutor_badge_id}: {self.previous_status} to {self.new_status}"


class TeachingLevel(models.TextChoices):
    KS1 = "ks1", _("KS1")
    KS2 = "ks2", _("KS2")
    KS3 = "ks3", _("KS3")
    GCSE = "gcse", _("GCSE")
    A_LEVEL = "a_level", _("A level")
    IB = "ib", _("International Baccalaureate")
    DEGREE = "degree", _("Degree")
    MENTORING = "mentoring", _("Mentoring")
    OTHER = "other", _("Other")


class SubjectOffered(BaseModel):
    tutor = models.ForeignKey(
        TutorProfile,
        on_delete=models.CASCADE,
        related_name="subject_offers",
    )
    subject = models.ForeignKey(
        Subject,
        on_delete=models.PROTECT,
        related_name="tutor_offers",
    )
    level = models.CharField(max_length=16, choices=TeachingLevel.choices)
    price_per_hour = models.DecimalField(max_digits=5, decimal_places=2)

    class Meta:
        ordering = ("subject__name", "level", "pk")
        constraints = [
            models.UniqueConstraint(
                fields=("tutor", "subject", "level"),
                name="unique_tutor_subject_offer_level",
            ),
            models.CheckConstraint(
                condition=Q(price_per_hour__gte=1) & Q(price_per_hour__lte=500),
                name="subject_offer_price_between_1_and_500",
            ),
        ]

    def clean(self):
        super().clean()
        if not self.pk and self.subject_id and not self.subject.active:
            raise ValidationError(
                {"subject": _("Choose an active subject for a new offer.")}
            )

    def __str__(self):
        return f"{self.subject} ({self.get_level_display()})"


class AvailabilityPeriod(models.TextChoices):
    MORNING = "morning", _("Morning")
    AFTERNOON = "afternoon", _("Afternoon")
    EVENING = "evening", _("Evening")


AVAILABILITY_PERIOD_TIME_RANGES = {
    AvailabilityPeriod.MORNING: "06:00-12:00",
    AvailabilityPeriod.AFTERNOON: "12:00-17:00",
    AvailabilityPeriod.EVENING: "17:00-21:00",
}
AVAILABILITY_PERIOD_HELP_TEXT = "All times are UK local time: " + "; ".join(
    f"{period.label.lower()} {AVAILABILITY_PERIOD_TIME_RANGES[period]}"
    for period in AvailabilityPeriod
)


class AvailabilitySlot(BaseModel):
    class Day(models.IntegerChoices):
        MONDAY = 0, _("Monday")
        TUESDAY = 1, _("Tuesday")
        WEDNESDAY = 2, _("Wednesday")
        THURSDAY = 3, _("Thursday")
        FRIDAY = 4, _("Friday")
        SATURDAY = 5, _("Saturday")
        SUNDAY = 6, _("Sunday")

    tutor = models.ForeignKey(
        TutorProfile,
        on_delete=models.CASCADE,
        related_name="availability_slots",
    )
    day = models.IntegerField(choices=Day.choices)
    period = models.CharField(
        max_length=9,
        choices=AvailabilityPeriod.choices,
        help_text=AVAILABILITY_PERIOD_HELP_TEXT,
    )

    class Meta:
        ordering = ("day", "period")
        constraints = [
            models.UniqueConstraint(
                fields=("tutor", "day", "period"),
                name="unique_tutor_availability_slot",
            ),
            models.CheckConstraint(
                condition=Q(day__gte=0) & Q(day__lte=6),
                name="availability_day_between_0_and_6",
            ),
            models.CheckConstraint(
                condition=Q(period__in=[period.value for period in AvailabilityPeriod]),
                name="availability_period_is_valid",
            ),
        ]
