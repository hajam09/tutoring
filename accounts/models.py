from datetime import date
from pathlib import Path
import secrets
import uuid
from uuid import uuid4

from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from tutors.storage import PrivateCertificateStorage


def profile_picture_upload_to(instance, filename):
    extension = Path(filename).suffix.lower()
    return f"profile_pictures/{uuid4().hex}{extension}"


class BaseModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class UserManager(BaseUserManager):
    use_in_migrations = True

    def _create_user(self, email, role, password, **extra_fields):
        if not email or not email.strip():
            raise ValueError("An email address is required.")

        user = self.model(
            email=email.strip().lower(),
            role=role,
            **extra_fields,
        )
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_user(self, email, role, password=None, **extra_fields):
        if not role:
            raise ValueError("A role is required.")
        if role not in User.Role.values:
            raise ValueError(f"Role must be one of {', '.join(User.Role.values)}.")
        if role == User.Role.ADMIN:
            raise ValueError("Use create_superuser() to create an admin user.")

        return self._create_user(email, role, password, **extra_fields)

    def create_superuser(self, email, password=None, **extra_fields):
        if extra_fields.get("is_staff", True) is not True:
            raise ValueError("Superuser must have is_staff=True.")
        if extra_fields.get("is_superuser", True) is not True:
            raise ValueError("Superuser must have is_superuser=True.")

        extra_fields.pop("role", None)
        extra_fields["is_staff"] = True
        extra_fields["is_superuser"] = True
        return self._create_user(
            email,
            User.Role.ADMIN,
            password,
            **extra_fields,
        )

    def get_by_natural_key(self, email):
        return self.get(email__iexact=email)

    async def aget_by_natural_key(self, email):
        return await self.aget(email__iexact=email)


class User(AbstractUser, BaseModel):
    class Role(models.TextChoices):
        TUTOR = "TUTOR", _("Tutor")
        STUDENT = "STUDENT", _("Student")
        PARENT = "PARENT", _("Parent")
        ADMIN = "ADMIN", _("Admin")

    username = None
    email = models.EmailField(_("email address"), unique=True)
    role = models.CharField(max_length=7, choices=Role.choices)
    picture = models.ImageField(
        upload_to=profile_picture_upload_to,
        storage=PrivateCertificateStorage(),
        null=True,
        blank=True,
    )
    email_verified_at = models.DateTimeField(null=True, blank=True)
    email_verification_sent_at = models.DateTimeField(null=True, blank=True)
    email_notifications_enabled = models.BooleanField(default=True)
    is_suspended = models.BooleanField(default=False)

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["first_name", "last_name"]

    objects = UserManager()

    def save(self, *args, **kwargs):
        if self.email:
            self.email = self.email.strip().lower()
        return super().save(*args, **kwargs)

    @property
    def is_email_verified(self):
        return self.is_superuser or self.email_verified_at is not None

    @property
    def public_name(self):
        first_name = self.first_name.strip()
        if self.role == self.Role.STUDENT:
            try:
                if self.student_profile.is_minor:
                    return first_name or "Student"
            except StudentProfile.DoesNotExist:
                return first_name or "Student"

        last_initial = self.last_name.strip()[:1]
        if first_name and last_initial:
            return f"{first_name} {last_initial}."
        return first_name or last_initial or "User"


class StudentProfile(BaseModel):
    user = models.OneToOneField(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="student_profile",
    )
    date_of_birth = models.DateField(null=True, blank=True)
    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)

    @property
    def age(self):
        if self.date_of_birth is None:
            return None

        today = timezone.localdate()
        try:
            birthday = self.date_of_birth.replace(year=today.year)
        except ValueError:
            birthday = date(today.year, 3, 1)
        return today.year - self.date_of_birth.year - (today < birthday)

    @property
    def is_minor(self):
        age = self.age
        return age is None or age < 18

    def clean(self):
        super().clean()
        if self.date_of_birth is None:
            return

        today = timezone.localdate()
        if self.date_of_birth > today:
            raise ValidationError(
                {"date_of_birth": _("Date of birth cannot be in the future.")}
            )
        if self.age > 100:
            raise ValidationError(
                {"date_of_birth": _("Age cannot be greater than 100 years.")}
            )


class ParentProfile(BaseModel):
    user = models.OneToOneField(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="parent_profile",
    )
    link_code = models.CharField(max_length=8, unique=True, editable=False)

    def save(self, *args, **kwargs):
        if self.link_code:
            return super().save(*args, **kwargs)

        manager = type(self).objects.using(self._state.db)
        for _ in range(20):
            candidate = generate_parent_link_code()
            if manager.filter(link_code=candidate).exists():
                continue

            self.link_code = candidate
            try:
                with transaction.atomic(using=self._state.db):
                    return super().save(*args, **kwargs)
            except IntegrityError:
                if manager.filter(link_code=candidate).exists():
                    self.link_code = ""
                    continue
                raise

        raise IntegrityError("Could not generate a unique parent link code.")


class ParentLinkLookupLimit(models.Model):
    class Scope(models.TextChoices):
        USER = "USER", "User"
        IP = "IP", "IP address"

    scope = models.CharField(max_length=4, choices=Scope.choices)
    key = models.CharField(max_length=64)
    window_started_at = models.DateTimeField()
    failures = models.PositiveSmallIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("scope", "key"),
                name="unique_parent_link_lookup_scope_key",
            )
        ]


class ParentLink(BaseModel):
    class Status(models.TextChoices):
        PENDING = "pending", _("Pending")
        APPROVED = "approved", _("Approved")
        REJECTED = "rejected", _("Rejected")
        CANCELLED = "cancelled", _("Cancelled")
        ENDED = "ended", _("Ended")

    student = models.ForeignKey(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="parent_links",
    )
    parent = models.ForeignKey(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="child_links",
    )
    status = models.CharField(
        max_length=9,
        choices=Status.choices,
        default=Status.PENDING,
    )
    requested_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    consent_given_at = models.DateTimeField(null=True, blank=True)
    consent_given_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="consented_parent_links",
    )
    consent_withdrawn_at = models.DateTimeField(null=True, blank=True)
    consent_withdrawn_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="withdrawn_parent_consents",
    )
    setup_email_sent_at = models.DateTimeField(null=True, blank=True)
    adult_consent_at = models.DateTimeField(null=True, blank=True)
    adult_lapse_notified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("student",),
                condition=models.Q(status__in=("pending", "approved")),
                name="unique_active_parent_link_per_student",
            )
        ]


class LegalAcceptance(models.Model):
    user = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="legal_acceptances",
    )
    accepted_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="legal_acceptances_given",
    )
    terms_version = models.CharField(max_length=32)
    privacy_version = models.CharField(max_length=32)
    accepted_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("-accepted_at", "-pk")


class DataExportAudit(models.Model):
    user = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="data_export_audits",
    )
    requested_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="requested_data_exports",
    )
    safeguarding_data_flagged = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        permissions = [
            ("review_dataexportaudit", "Can review data export flags"),
        ]


class DeletionRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = "PENDING", _("Pending")
        APPROVED = "APPROVED", _("Approved")
        REJECTED = "REJECTED", _("Rejected")

    user = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="deletion_requests",
    )
    requested_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="submitted_deletion_requests",
    )
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.PENDING,
    )
    reviewed_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_deletion_requests",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("created_at", "pk")
        permissions = [
            ("approve_deletionrequest", "Can approve data deletion requests"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=("user",),
                condition=models.Q(status="PENDING"),
                name="one_pending_data_deletion_per_user",
            ),
        ]


PARENT_LINK_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def generate_parent_link_code():
    return "".join(secrets.choice(PARENT_LINK_CODE_ALPHABET) for _ in range(8))
