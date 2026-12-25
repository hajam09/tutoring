from pathlib import Path
from uuid import uuid4
from datetime import date

from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _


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
        null=True,
        blank=True,
    )
    email_verified_at = models.DateTimeField(null=True, blank=True)
    email_verification_sent_at = models.DateTimeField(null=True, blank=True)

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


class TutorProfile(BaseModel):
    user = models.OneToOneField(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="tutor_profile",
    )


class StudentProfile(BaseModel):
    user = models.OneToOneField(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="student_profile",
    )
    date_of_birth = models.DateField(null=True, blank=True)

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
