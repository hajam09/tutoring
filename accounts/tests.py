from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import authenticate, get_user_model
from django.core import mail
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone
from django.views import View

from .decorators import verified_email_required
from .mixins import VerifiedEmailRequiredMixin
from .models import ParentProfile, StudentProfile, TutorProfile
from .verification import create_verification_token

User = get_user_model()
PROFILE_MODELS = {
    User.Role.TUTOR: TutorProfile,
    User.Role.STUDENT: StudentProfile,
    User.Role.PARENT: ParentProfile,
}


class UserModelTests(TestCase):
    def test_create_user_for_each_role(self):
        for role in (User.Role.TUTOR, User.Role.STUDENT, User.Role.PARENT):
            with self.subTest(role=role):
                user = User.objects.create_user(
                    email=f"{role.lower()}@example.com",
                    role=role,
                    password="Valid-password-123",
                )
                user.save()
                self.assertEqual(user.role, role)
                for profile_role, profile_model in PROFILE_MODELS.items():
                    expected_count = int(profile_role == role)
                    self.assertEqual(
                        profile_model.objects.filter(user=user).count(),
                        expected_count,
                    )

    def test_create_superuser_sets_admin_permissions_and_role(self):
        user = User.objects.create_superuser(
            email="ADMIN@example.com",
            password="Valid-password-123",
        )

        self.assertEqual(user.email, "admin@example.com")
        self.assertEqual(user.role, User.Role.ADMIN)
        self.assertTrue(user.is_staff)
        self.assertTrue(user.is_superuser)
        self.assertTrue(user.is_email_verified)
        self.assertFalse(
            any(profile_model.objects.filter(user=user).exists()
                for profile_model in PROFILE_MODELS.values())
        )

    def test_create_user_requires_email_and_role(self):
        with self.assertRaises(TypeError):
            User.objects.create_user(role=User.Role.STUDENT)
        with self.assertRaises(ValueError):
            User.objects.create_user(email="", role=User.Role.STUDENT)
        with self.assertRaises(TypeError):
            User.objects.create_user(email="student@example.com")
        with self.assertRaises(ValueError):
            User.objects.create_user(
                email="student@example.com",
                role="",
            )

    def test_create_user_rejects_admin_role(self):
        with self.assertRaises(ValueError):
            User.objects.create_user(
                email="admin@example.com",
                role=User.Role.ADMIN,
            )

    def test_email_uniqueness_is_case_insensitive(self):
        User.objects.create_user(
            email="Student@example.com",
            role=User.Role.STUDENT,
        )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                User.objects.create_user(
                    email="STUDENT@EXAMPLE.COM",
                    role=User.Role.PARENT,
                )

    def test_email_is_lowercase_when_user_is_edited(self):
        user = User.objects.create_user(
            email="student@example.com",
            role=User.Role.STUDENT,
        )
        user.email = "STUDENT@EXAMPLE.COM"
        user.save()

        self.assertEqual(user.email, "student@example.com")
        self.assertEqual(User.objects.get(pk=user.pk).email, "student@example.com")

    def test_login_accepts_mixed_case_email(self):
        user = User.objects.create_user(
            email="student@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
        )

        authenticated_user = authenticate(
            username="StUdEnT@Example.COM",
            password="Valid-password-123",
        )

        self.assertEqual(authenticated_user, user)


class UserAdminTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            email="admin@example.com",
            password="Valid-password-123",
            first_name="Site",
            last_name="Admin",
        )
        self.client.force_login(self.admin)

    def test_add_page_loads_with_role_and_without_username(self):
        response = self.client.get(reverse("admin:accounts_user_add"))

        self.assertEqual(response.status_code, 200)
        self.assertIn("role", response.context["adminform"].form.fields)
        self.assertNotIn("username", response.context["adminform"].form.fields)

    def test_change_page_loads_with_role_and_without_username(self):
        response = self.client.get(
            reverse("admin:accounts_user_change", args=(self.admin.pk,))
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("role", response.context["adminform"].form.fields)
        self.assertNotIn("username", response.context["adminform"].form.fields)

    def test_admin_add_creates_the_matching_profile(self):
        response = self.client.post(
            reverse("admin:accounts_user_add"),
            {
                "email": "new.tutor@example.com",
                "first_name": "New",
                "last_name": "Tutor",
                "role": User.Role.TUTOR,
                "usable_password": "true",
                "password1": "Abundance-Quiet-Maple-47!",
                "password2": "Abundance-Quiet-Maple-47!",
                "_save": "Save",
            },
        )

        self.assertEqual(response.status_code, 302)
        user = User.objects.get(email="new.tutor@example.com")
        self.assertTrue(TutorProfile.objects.filter(user=user).exists())


class RegistrationTests(TestCase):
    def registration_data(self, **overrides):
        data = {
            "first_name": "Casey",
            "last_name": "Example",
            "email": "casey@example.com",
            "role": User.Role.STUDENT,
            "password": "Quiet-Mountain-78-Cloud!",
            "password_confirmation": "Quiet-Mountain-78-Cloud!",
        }
        data.update(overrides)
        return data

    def create_unverified_user(self, email="casey@example.com"):
        return User.objects.create_user(
            email=email,
            role=User.Role.STUDENT,
            password="Quiet-Mountain-78-Cloud!",
            first_name="Casey",
            last_name="Example",
        )

    def verification_url(self, user, token=None):
        token = token or create_verification_token(user)
        return reverse("accounts:verify_email", kwargs={"token": token})

    def test_registration_sends_email_and_does_not_log_user_in(self):
        response = self.client.post(
            reverse("accounts:register"),
            self.registration_data(),
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        user = User.objects.get(email="casey@example.com")
        self.assertIsNone(user.email_verified_at)
        self.assertIsNotNone(user.email_verification_sent_at)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["casey@example.com"])
        self.assertRegex(
            mail.outbox[0].body,
            r"http://testserver/accounts/verify/.+",
        )
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_registration_rejects_admin_role_and_duplicate_email(self):
        admin_response = self.client.post(
            reverse("accounts:register"),
            self.registration_data(
                email="attempt@example.com",
                role=User.Role.ADMIN,
            ),
        )
        self.assertEqual(admin_response.status_code, 200)
        self.assertFalse(User.objects.filter(email="attempt@example.com").exists())

        self.create_unverified_user()
        duplicate_response = self.client.post(
            reverse("accounts:register"),
            self.registration_data(email="CASEY@EXAMPLE.COM"),
        )
        self.assertEqual(duplicate_response.status_code, 200)
        self.assertEqual(User.objects.filter(email="casey@example.com").count(), 1)

    def test_registration_uses_password_validators(self):
        response = self.client.post(
            reverse("accounts:register"),
            self.registration_data(
                password="short",
                password_confirmation="short",
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(email="casey@example.com").exists())

    def test_registration_requires_first_and_last_name(self):
        response = self.client.post(
            reverse("accounts:register"),
            self.registration_data(first_name="", last_name=""),
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(email="casey@example.com").exists())

    def test_verification_link_is_valid_once(self):
        user = self.create_unverified_user()
        url = self.verification_url(user)

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        user.refresh_from_db()
        self.assertIsNotNone(user.email_verified_at)

        reused_response = self.client.get(url)
        self.assertEqual(reused_response.status_code, 400)

    def test_expired_verification_link_is_rejected(self):
        user = self.create_unverified_user()
        with patch("django.core.signing.time.time", return_value=1_000_000):
            token = create_verification_token(user)

        response = self.client.get(self.verification_url(user, token))

        self.assertEqual(response.status_code, 400)
        user.refresh_from_db()
        self.assertIsNone(user.email_verified_at)

    def test_tampered_verification_link_is_rejected(self):
        user = self.create_unverified_user()
        token = f"{create_verification_token(user)}tampered"

        response = self.client.get(self.verification_url(user, token))

        self.assertEqual(response.status_code, 400)
        user.refresh_from_db()
        self.assertIsNone(user.email_verified_at)

    def test_resend_cooldown_and_generic_response(self):
        user = self.create_unverified_user()
        user.email_verification_sent_at = timezone.now() - timedelta(minutes=4)
        user.save(update_fields=["email_verification_sent_at"])

        existing_response = self.client.post(
            reverse("accounts:resend_verification"),
            {"email": user.email},
            follow=True,
        )
        missing_response = self.client.post(
            reverse("accounts:resend_verification"),
            {"email": "missing@example.com"},
            follow=True,
        )
        self.assertEqual(existing_response.content, missing_response.content)
        self.assertEqual(len(mail.outbox), 0)

        now = timezone.now()
        user.email_verification_sent_at = now - timedelta(minutes=5)
        user.save(update_fields=["email_verification_sent_at"])
        with patch("accounts.views.timezone.now", return_value=now):
            self.client.post(
                reverse("accounts:resend_verification"),
                {"email": user.email},
                follow=True,
            )
        self.assertEqual(len(mail.outbox), 1)

        with patch("accounts.views.timezone.now", return_value=now):
            self.client.post(
                reverse("accounts:resend_verification"),
                {"email": user.email},
                follow=True,
            )
        self.assertEqual(len(mail.outbox), 1)


@verified_email_required
def protected_functional_view(request):
    return HttpResponse("protected")


class ProtectedClassView(VerifiedEmailRequiredMixin, View):
    def get(self, request):
        return HttpResponse("protected")


class VerifiedEmailAccessTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="unverified@example.com",
            role=User.Role.STUDENT,
            password="Quiet-Mountain-78-Cloud!",
        )
        self.factory = RequestFactory()

    def test_decorator_blocks_unverified_users(self):
        request = self.factory.get("/booking/")
        request.user = self.user

        with self.assertRaises(PermissionDenied):
            protected_functional_view(request)

    def test_mixin_blocks_unverified_users(self):
        request = self.factory.get("/booking/")
        request.user = self.user

        with self.assertRaises(PermissionDenied):
            ProtectedClassView.as_view()(request)
