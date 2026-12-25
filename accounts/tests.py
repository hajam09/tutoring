import os
from io import BytesIO
import re
from datetime import date, timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import authenticate, get_user_model
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse
from django.test import RequestFactory, TestCase, override_settings
from django.urls import get_resolver, reverse
from django.urls.resolvers import URLPattern, URLResolver
from django.utils import timezone
from django.views import View
from django.views.generic.detail import DetailView
from PIL import Image

from .forms import MAX_PROFILE_PICTURE_SIZE
from .permissions import (
    OwnershipRequiredMixin,
    RoleRequiredMixin,
    VerifiedEmailRequiredMixin,
    role_required,
    verified_email_required,
)
from .models import (
    PARENT_LINK_CODE_ALPHABET,
    ParentLinkLookupLimit,
    ParentProfile,
    StudentProfile,
    TutorProfile,
)
from .services import (
    ParentCodeLookupRefused,
    format_parent_link_code,
    lookup_parent_by_code,
)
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

    def test_admin_can_edit_student_date_of_birth(self):
        student = User.objects.create_user(
            email="student@example.com",
            role=User.Role.STUDENT,
            first_name="Casey",
            last_name="Student",
        )
        profile = StudentProfile.objects.get(user=student)

        response = self.client.post(
            reverse("admin:accounts_studentprofile_change", args=(profile.pk,)),
            {
                "user": student.pk,
                "date_of_birth": "2000-01-01",
                "_save": "Save",
            },
        )

        self.assertEqual(response.status_code, 302)
        profile.refresh_from_db()
        self.assertEqual(profile.date_of_birth, date(2000, 1, 1))


class StudentProfileAgeTests(TestCase):
    def test_age_on_day_before_on_and_after_13th_birthday(self):
        profile = StudentProfile(date_of_birth=date(2013, 6, 15))
        cases = (
            (date(2026, 6, 14), 12, True),
            (date(2026, 6, 15), 13, True),
            (date(2026, 6, 16), 13, True),
        )

        for today, expected_age, expected_minor in cases:
            with self.subTest(today=today):
                with patch("accounts.models.timezone.localdate", return_value=today):
                    self.assertEqual(profile.age, expected_age)
                    self.assertEqual(profile.is_minor, expected_minor)

    def test_age_on_day_before_on_and_after_18th_birthday(self):
        profile = StudentProfile(date_of_birth=date(2008, 6, 15))
        cases = (
            (date(2026, 6, 14), 17, True),
            (date(2026, 6, 15), 18, False),
            (date(2026, 6, 16), 18, False),
        )

        for today, expected_age, expected_minor in cases:
            with self.subTest(today=today):
                with patch("accounts.models.timezone.localdate", return_value=today):
                    self.assertEqual(profile.age, expected_age)
                    self.assertEqual(profile.is_minor, expected_minor)

    def test_february_29_birthday_is_march_1_in_non_leap_years(self):
        profile = StudentProfile(date_of_birth=date(2008, 2, 29))
        cases = (
            (date(2024, 2, 28), 15),
            (date(2024, 2, 29), 16),
            (date(2025, 2, 28), 16),
            (date(2025, 3, 1), 17),
        )

        for today, expected_age in cases:
            with self.subTest(today=today):
                with patch("accounts.models.timezone.localdate", return_value=today):
                    self.assertEqual(profile.age, expected_age)

    def test_missing_date_is_minor_and_invalid_dates_fail_validation(self):
        profile = StudentProfile(date_of_birth=None)
        self.assertIsNone(profile.age)
        self.assertTrue(profile.is_minor)

        invalid_dates = (
            (date(2026, 6, 2), date(2026, 6, 1)),
            (date(1925, 6, 1), date(2026, 6, 1)),
        )
        for date_of_birth, today in invalid_dates:
            with self.subTest(date_of_birth=date_of_birth):
                profile.date_of_birth = date_of_birth
                with patch("accounts.models.timezone.localdate", return_value=today):
                    with self.assertRaises(ValidationError):
                        profile.clean()


class RegistrationTests(TestCase):
    def registration_data(self, **overrides):
        data = {
            "first_name": "Casey",
            "last_name": "Example",
            "email": "casey@example.com",
            "role": User.Role.STUDENT,
            "date_of_birth": "2000-01-01",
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

    def test_student_registration_requires_date_of_birth(self):
        data = self.registration_data()
        data.pop("date_of_birth")

        response = self.client.post(reverse("accounts:register"), data)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(email="casey@example.com").exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_under_13_registration_creates_nothing_and_sends_no_email(self):
        today = timezone.localdate()
        date_of_birth = date(today.year - 12, 1, 1)
        email = "young.student@example.com"

        response = self.client.post(
            reverse("accounts:register"),
            self.registration_data(
                email=email,
                date_of_birth=date_of_birth.isoformat(),
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "parent or guardian")
        self.assertFalse(User.objects.filter(email=email).exists())
        self.assertEqual(StudentProfile.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

    def test_registration_rejects_future_and_over_100_birthdays(self):
        today = timezone.localdate()
        invalid_dates = (
            ("future@example.com", today + timedelta(days=1)),
            ("centenarian@example.com", date(today.year - 101, 1, 1)),
        )
        for email, date_of_birth in invalid_dates:
            with self.subTest(date_of_birth=date_of_birth):
                response = self.client.post(
                    reverse("accounts:register"),
                    self.registration_data(
                        email=email,
                        date_of_birth=date_of_birth.isoformat(),
                    ),
                )
                self.assertEqual(response.status_code, 200)
                self.assertFalse(User.objects.filter(email=email).exists())
        self.assertEqual(StudentProfile.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

    def test_tutors_and_parents_ignore_date_of_birth(self):
        for role in (User.Role.TUTOR, User.Role.PARENT):
            with self.subTest(role=role):
                email = f"{role.lower()}@example.com"
                response = self.client.post(
                    reverse("accounts:register"),
                    self.registration_data(
                        email=email,
                        role=role,
                        date_of_birth="not-a-date",
                    ),
                )

                self.assertEqual(response.status_code, 302)
                user = User.objects.get(email=email)
                self.assertFalse(StudentProfile.objects.filter(user=user).exists())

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


@role_required(User.Role.TUTOR)
def tutor_only_view(request):
    return HttpResponse("tutor only")


class TutorOnlyView(RoleRequiredMixin, View):
    allowed_roles = (User.Role.TUTOR,)

    def get(self, request):
        return HttpResponse("tutor only")


class AuthenticationAndDashboardTests(TestCase):
    password = "Winding-River-62-Lantern!"

    def create_user(self, role=User.Role.STUDENT, email="person@example.com"):
        return User.objects.create_user(
            email=email,
            role=role,
            password=self.password,
            first_name="Casey",
            last_name=role.title(),
        )

    def login(self, user, **extra_data):
        data = {
            "username": user.email,
            "password": self.password,
        }
        data.update(extra_data)
        return self.client.post(
            reverse("accounts:login"),
            data,
            follow=True,
        )

    def test_login_accepts_correct_and_mixed_case_email(self):
        user = self.create_user()

        response = self.login(user)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "accounts/student_dashboard.html")

        self.client.logout()
        response = self.client.post(
            reverse("accounts:login"),
            {
                "username": "PERSON@Example.COM",
                "password": self.password,
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "accounts/student_dashboard.html")

    def test_login_rejects_wrong_password(self):
        user = self.create_user()
        response = self.client.post(
            reverse("accounts:login"),
            {"username": user.email, "password": "wrong-password"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.wsgi_request.user.is_authenticated)

    def test_login_redirects_each_role_to_its_dashboard(self):
        role_templates = {
            User.Role.TUTOR: "accounts/tutor_dashboard.html",
            User.Role.STUDENT: "accounts/student_dashboard.html",
            User.Role.PARENT: "accounts/parent_dashboard.html",
        }
        for role, template in role_templates.items():
            with self.subTest(role=role):
                user = self.create_user(role=role, email=f"{role.lower()}@example.com")
                response = self.login(user)

                self.assertEqual(response.status_code, 200)
                self.assertTemplateUsed(response, template)
                self.assertContains(response, user.get_full_name())
                self.client.logout()

    def test_admin_login_redirects_to_admin(self):
        admin = User.objects.create_superuser(
            email="admin@example.com",
            password=self.password,
            first_name="Site",
            last_name="Admin",
        )

        response = self.login(admin)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request["PATH_INFO"], reverse("admin:index"))

    def test_external_next_url_is_ignored(self):
        user = self.create_user()
        response = self.client.post(
            reverse("accounts:login"),
            {
                "username": user.email,
                "password": self.password,
                "next": "https://attacker.example/",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("accounts:dashboard"))

    def test_logout_rejects_get_and_accepts_post(self):
        user = self.create_user()
        self.client.force_login(user)

        get_response = self.client.get(reverse("accounts:logout"))
        self.assertEqual(get_response.status_code, 405)

        post_response = self.client.post(reverse("accounts:logout"))
        self.assertEqual(post_response.status_code, 302)
        dashboard_response = self.client.get(
            reverse("accounts:student_dashboard")
        )
        self.assertEqual(dashboard_response.status_code, 302)
        self.assertIn(reverse("accounts:login"), dashboard_response["Location"])

    def test_cross_role_dashboard_is_forbidden_and_unverified_banner_is_shown(self):
        user = self.create_user(role=User.Role.STUDENT)
        self.client.force_login(user)

        response = self.client.get(reverse("accounts:tutor_dashboard"))

        self.assertEqual(response.status_code, 403)
        own_dashboard = self.client.get(reverse("accounts:student_dashboard"))
        self.assertEqual(own_dashboard.status_code, 200)
        self.assertContains(own_dashboard, "Your email address is not verified.")
        self.assertContains(
            own_dashboard,
            reverse("accounts:resend_verification"),
        )

    def test_logged_out_user_is_sent_to_login_from_dashboard(self):
        response = self.client.get(reverse("accounts:tutor_dashboard"))

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("accounts:login"), response["Location"])

    def test_role_decorator_and_mixin_forbid_other_roles(self):
        user = self.create_user(role=User.Role.STUDENT)
        request = RequestFactory().get("/tutor-only/")
        request.user = user

        with self.assertRaises(PermissionDenied):
            tutor_only_view(request)
        with self.assertRaises(PermissionDenied):
            TutorOnlyView.as_view()(request)

    def test_password_change_uses_django_auth_view(self):
        user = self.create_user()
        self.client.force_login(user)
        new_password = "New-Mountain-58-Window!"

        response = self.client.post(
            reverse("accounts:password_change"),
            {
                "old_password": self.password,
                "new_password1": new_password,
                "new_password2": new_password,
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "accounts/password_change_done.html")
        self.assertIsNotNone(authenticate(email=user.email, password=new_password))

    def test_password_reset_flow_and_reused_link(self):
        user = self.create_user()
        reset_url = reverse("accounts:password_reset")

        response = self.client.post(
            reset_url,
            {"email": user.email},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "accounts/password_reset_done.html")
        self.assertEqual(len(mail.outbox), 1)

        missing_response = self.client.post(
            reset_url,
            {"email": "missing@example.com"},
            follow=True,
        )
        self.assertEqual(response.content, missing_response.content)

        reset_link = re.search(
            r"http://testserver/accounts/reset/[^\s]+",
            mail.outbox[0].body,
        ).group(0)
        confirm_response = self.client.get(reset_link, follow=True)
        self.assertEqual(confirm_response.status_code, 200)
        self.assertContains(confirm_response, 'name="new_password1"')

        confirm_path = confirm_response.request["PATH_INFO"]
        new_password = "Fresh-Ocean-94-Lantern!"
        complete_response = self.client.post(
            confirm_path,
            {
                "new_password1": new_password,
                "new_password2": new_password,
            },
            follow=True,
        )
        self.assertEqual(complete_response.status_code, 200)
        self.assertTemplateUsed(
            complete_response,
            "accounts/password_reset_complete.html",
        )
        self.assertIsNotNone(authenticate(email=user.email, password=new_password))

        reused_response = self.client.get(reset_link)
        self.assertEqual(reused_response.status_code, 200)
        self.assertFalse(reused_response.context["validlink"])


class ProfilePageTests(TestCase):
    def setUp(self):
        self.media_directory = TemporaryDirectory()
        self.addCleanup(self.media_directory.cleanup)
        override = override_settings(MEDIA_ROOT=self.media_directory.name)
        override.enable()
        self.addCleanup(override.disable)
        self.user = User.objects.create_user(
            email="student@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
            first_name="Before",
            last_name="Name",
        )
        self.profile = StudentProfile.objects.get(user=self.user)
        self.profile.date_of_birth = date(2008, 3, 4)
        self.profile.save(update_fields=["date_of_birth"])
        self.client.force_login(self.user)
        self.profile_url = reverse("accounts:profile")

    def make_image_upload(
        self,
        image_format="PNG",
        *,
        size=(640, 480),
        name=None,
        exif=None,
    ):
        output = BytesIO()
        image = Image.new("RGB", size, color="teal")
        save_options = {}
        if exif:
            image_exif = Image.Exif()
            for key, value in exif.items():
                image_exif[key] = value
            save_options["exif"] = image_exif
        image.save(output, format=image_format, **save_options)
        extension = {
            "JPEG": "jpg",
            "PNG": "png",
            "WEBP": "webp",
            "GIF": "gif",
        }[image_format]
        return SimpleUploadedFile(
            name or f"upload.{extension}",
            output.getvalue(),
            content_type=f"image/{extension}",
        )

    def test_name_update_ignores_tampered_read_only_fields_and_shows_avatar(self):
        page = self.client.get(self.profile_url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "images/default-avatar.svg")
        form = page.context["form"]
        self.assertEqual(
            set(form.fields),
            {"first_name", "last_name", "picture", "clear_picture"},
        )
        self.assertNotContains(page, "student_profile.age")

        response = self.client.post(
            self.profile_url,
            {
                "first_name": "Updated",
                "last_name": "Student",
                "email": "changed@example.com",
                "role": User.Role.PARENT,
                "date_of_birth": "2000-01-01",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.profile.refresh_from_db()
        self.assertEqual(self.user.first_name, "Updated")
        self.assertEqual(self.user.email, "student@example.com")
        self.assertEqual(self.user.role, User.Role.STUDENT)
        self.assertEqual(self.profile.date_of_birth, date(2008, 3, 4))

    def test_valid_picture_is_resized_saved_with_random_name(self):
        for image_format, extension, expected_format in (
            ("PNG", "png", "PNG"),
            ("JPEG", "jpg", "JPEG"),
            ("WEBP", "webp", "WEBP"),
        ):
            with self.subTest(image_format=image_format):
                upload = self.make_image_upload(
                    image_format=image_format,
                    size=(1024, 800),
                    name=f"upload.{extension}",
                )
                response = self.client.post(
                    self.profile_url,
                    {
                        "first_name": "Before",
                        "last_name": "Name",
                        "picture": upload,
                    },
                )

                self.assertEqual(response.status_code, 302)
                self.user.refresh_from_db()
                self.assertTrue(self.user.picture.name.startswith("profile_pictures/"))
                self.assertNotIn("upload", self.user.picture.name)
                with Image.open(self.user.picture.path) as image:
                    self.assertLessEqual(max(image.size), 512)
                    self.assertEqual(image.format, expected_format)

    def test_wrong_format_and_renamed_text_file_are_rejected(self):
        invalid_uploads = (
            self.make_image_upload(image_format="GIF", name="picture.png"),
            SimpleUploadedFile(
                "picture.png",
                b"this is not an image",
                content_type="image/png",
            ),
        )
        for upload in invalid_uploads:
            with self.subTest(filename=upload.name):
                response = self.client.post(
                    self.profile_url,
                    {
                        "first_name": "Before",
                        "last_name": "Name",
                        "picture": upload,
                    },
                )
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context["form"].errors)

        self.user.refresh_from_db()
        self.assertFalse(self.user.picture)

    def test_oversized_file_is_rejected(self):
        upload = SimpleUploadedFile(
            "large.png",
            b"x" * (MAX_PROFILE_PICTURE_SIZE + 1),
            content_type="image/png",
        )

        response = self.client.post(
            self.profile_url,
            {
                "first_name": "Before",
                "last_name": "Name",
                "picture": upload,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors)
        self.user.refresh_from_db()
        self.assertFalse(self.user.picture)

    def test_pixel_dimensions_over_limit_are_rejected(self):
        upload = self.make_image_upload(size=(5000, 5000))

        response = self.client.post(
            self.profile_url,
            {
                "first_name": "Before",
                "last_name": "Name",
                "picture": upload,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors)
        self.user.refresh_from_db()
        self.assertFalse(self.user.picture)

    def test_resaved_picture_drops_exif_metadata(self):
        upload = self.make_image_upload(
            image_format="JPEG",
            name="location.jpg",
            exif={270: "Sensitive location metadata"},
        )

        response = self.client.post(
            self.profile_url,
            {
                "first_name": "Before",
                "last_name": "Name",
                "picture": upload,
            },
        )

        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        with Image.open(self.user.picture.path) as image:
            self.assertEqual(dict(image.getexif()), {})

    def test_replacing_and_removing_picture_deletes_old_file(self):
        first_response = self.client.post(
            self.profile_url,
            {
                "first_name": "Before",
                "last_name": "Name",
                "picture": self.make_image_upload(name="first.png"),
            },
        )
        self.assertEqual(first_response.status_code, 302)
        self.user.refresh_from_db()
        old_path = self.user.picture.path
        self.assertTrue(os.path.exists(old_path))

        replace_response = self.client.post(
            self.profile_url,
            {
                "first_name": "Before",
                "last_name": "Name",
                "picture": self.make_image_upload(name="second.png"),
            },
        )
        self.assertEqual(replace_response.status_code, 302)
        self.assertFalse(os.path.exists(old_path))
        self.user.refresh_from_db()
        replacement_path = self.user.picture.path
        self.assertTrue(os.path.exists(replacement_path))

        remove_response = self.client.post(
            self.profile_url,
            {
                "first_name": "Before",
                "last_name": "Name",
                "clear_picture": "on",
            },
        )
        self.assertEqual(remove_response.status_code, 302)
        self.assertFalse(os.path.exists(replacement_path))
        self.user.refresh_from_db()
        self.assertFalse(self.user.picture)


URL_ACCESS_TABLE = {
    "home": "public",
    "accounts:login": "public",
    "accounts:logout": "authenticated",
    "accounts:password_change": "authenticated",
    "accounts:password_change_done": "authenticated",
    "accounts:password_reset": "public",
    "accounts:password_reset_done": "public",
    "accounts:password_reset_confirm": "public",
    "accounts:password_reset_complete": "public",
    "accounts:register": "public",
    "accounts:profile": "authenticated",
    "accounts:check_email": "public",
    "accounts:verify_email": "public",
    "accounts:resend_verification": "public",
    "accounts:dashboard": "authenticated",
    "accounts:tutor_dashboard": User.Role.TUTOR,
    "accounts:student_dashboard": User.Role.STUDENT,
    "accounts:parent_dashboard": User.Role.PARENT,
    "accounts:confirm_parent_link_code_regeneration": "verified_parent",
    "accounts:regenerate_parent_link_code": "verified_parent",
    "accounts:confirm_parent_link_code_regeneration": "verified_parent",
    "accounts:regenerate_parent_link_code": "verified_parent",
}


def named_project_urls(url_patterns, namespace="", prefix=""):
    for pattern in url_patterns:
        route = str(pattern.pattern)
        current_prefix = f"{prefix}{route}"
        if isinstance(pattern, URLResolver):
            if current_prefix.startswith("admin/"):
                continue
            current_namespace = namespace
            if pattern.namespace:
                current_namespace = (
                    f"{namespace}:{pattern.namespace}" if namespace else pattern.namespace
                )
            yield from named_project_urls(
                pattern.url_patterns,
                namespace=current_namespace,
                prefix=current_prefix,
            )
        elif isinstance(pattern, URLPattern):
            if current_prefix.startswith("admin/") or current_prefix.startswith("media/"):
                continue
            if pattern.name is not None:
                name = f"{namespace}:{pattern.name}" if namespace else pattern.name
                yield name, current_prefix
            else:
                yield f"<unnamed>:{current_prefix}", current_prefix


class TableDrivenPermissionsTests(TestCase):
    def setUp(self):
        self.users = {
            "unverified": User.objects.create_user(
                email="unverified@example.com",
                role=User.Role.STUDENT,
                password="Valid-password-123",
            ),
            "unverified_parent": User.objects.create_user(
                email="unverified-parent@example.com",
                role=User.Role.PARENT,
                password="Valid-password-123",
            ),
            "tutor": User.objects.create_user(
                email="tutor@example.com",
                role=User.Role.TUTOR,
                password="Valid-password-123",
            ),
            "student": User.objects.create_user(
                email="student@example.com",
                role=User.Role.STUDENT,
                password="Valid-password-123",
            ),
            "parent": User.objects.create_user(
                email="parent@example.com",
                role=User.Role.PARENT,
                password="Valid-password-123",
            ),
            "admin": User.objects.create_superuser(
                email="admin@example.com",
                password="Valid-password-123",
            ),
        }
        for user_name in ("tutor", "student", "parent"):
            self.users[user_name].email_verified_at = timezone.now()
            self.users[user_name].save(update_fields=["email_verified_at"])

    def url_for(self, route_name):
        kwargs = {
            "accounts:password_reset_confirm": {
                "uidb64": "invalid",
                "token": "invalid-token",
            },
            "accounts:verify_email": {"token": "tampered"},
        }
        return reverse(route_name, kwargs=kwargs.get(route_name))

    def make_request(self, route_name, user_name):
        self.client.logout()
        if user_name != "visitor":
            self.client.force_login(self.users[user_name])

        url = self.url_for(route_name)
        if route_name == "accounts:logout":
            return self.client.post(url)
        if route_name == "accounts:regenerate_parent_link_code":
            return self.client.post(url, {"confirm": "yes"})
        return self.client.get(url)

    def test_every_project_url_matches_the_access_table(self):
        actual_route_names = {
            name for name, _ in named_project_urls(get_resolver().url_patterns)
        }
        self.assertEqual(actual_route_names, set(URL_ACCESS_TABLE))

        user_kinds = (
            "visitor",
            "unverified",
            "unverified_parent",
            "tutor",
            "student",
            "parent",
            "admin",
        )
        for route_name, policy in URL_ACCESS_TABLE.items():
            for user_kind in user_kinds:
                with self.subTest(route=route_name, user=user_kind):
                    response = self.make_request(route_name, user_kind)
                    if user_kind == "visitor" and policy != "public":
                        self.assertEqual(response.status_code, 302)
                        self.assertIn(
                            reverse("accounts:login"),
                            response["Location"],
                        )
                    elif policy == "public":
                        self.assertNotEqual(response.status_code, 403)
                        if user_kind == "visitor":
                            self.assertNotIn(
                                reverse("accounts:login"),
                                response.get("Location", ""),
                            )
                    elif policy == "authenticated":
                        self.assertNotEqual(response.status_code, 403)
                        if route_name == "accounts:dashboard":
                            self.assertEqual(response.status_code, 302)
                    elif policy == "verified_parent":
                        if user_kind == "parent":
                            expected_status = (
                                302
                                if route_name == "accounts:regenerate_parent_link_code"
                                else 200
                            )
                            self.assertEqual(response.status_code, expected_status)
                        else:
                            self.assertEqual(response.status_code, 403)
                    elif policy == self.users[user_kind].role:
                        self.assertEqual(response.status_code, 200)
                    else:
                        self.assertEqual(response.status_code, 403)

    def test_unlisted_named_project_url_fails_route_table_coverage(self):
        actual_route_names = {
            name for name, _ in named_project_urls(get_resolver().url_patterns)
        }
        self.assertFalse(actual_route_names - set(URL_ACCESS_TABLE))
        self.assertFalse(set(URL_ACCESS_TABLE) - actual_route_names)

    def test_forbidden_and_missing_pages_use_custom_templates(self):
        self.client.force_login(self.users["student"])
        forbidden = self.client.get(reverse("accounts:tutor_dashboard"))
        missing = self.client.get("/not-a-project-page/")

        self.assertEqual(forbidden.status_code, 403)
        self.assertTemplateUsed(forbidden, "403.html")
        self.assertEqual(missing.status_code, 404)
        self.assertTemplateUsed(missing, "404.html")


class TestOwnedObjectView(OwnershipRequiredMixin, DetailView):
    queryset = StudentProfile.objects.all()
    owner_field = "user"

    def render_to_response(self, context, **response_kwargs):
        return HttpResponse(str(self.object.pk), **response_kwargs)


class OwnershipPermissionTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            email="owner@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
        )
        self.other_user = User.objects.create_user(
            email="other@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
        )
        self.owned_profile = StudentProfile.objects.get(user=self.owner)
        self.other_profile = StudentProfile.objects.get(user=self.other_user)
        self.factory = RequestFactory()

    def test_owner_can_get_object_and_another_user_gets_404(self):
        request = self.factory.get("/test-profile/")
        request.user = self.owner
        response = TestOwnedObjectView.as_view()(
            request,
            pk=self.owned_profile.pk,
        )
        self.assertEqual(response.status_code, 200)

        request = self.factory.get("/test-profile/")
        request.user = self.owner
        with self.assertRaises(Http404):
            TestOwnedObjectView.as_view()(
                request,
                pk=self.other_profile.pk,
            )


class ParentLinkCodeTests(TestCase):
    def setUp(self):
        self.parent = User.objects.create_user(
            email="parent@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        self.parent_profile = ParentProfile.objects.get(user=self.parent)
        self.requester = User.objects.create_user(
            email="student@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
        )

    def assert_lookup_refused(self, code, requester=None, ip="192.0.2.1"):
        with self.assertRaises(ParentCodeLookupRefused) as raised:
            lookup_parent_by_code(code, requester or self.requester, ip)
        self.assertEqual(
            str(raised.exception),
            "Unable to find a parent for this code.",
        )

    def test_code_format_and_uniqueness(self):
        code = self.parent_profile.link_code
        self.assertRegex(code, r"^[A-HJ-KM-NP-Z2-9]{8}$")
        self.assertEqual(len(code), 8)

        other_parent = User.objects.create_user(
            email="another-parent@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
        )
        other_code = other_parent.parent_profile.link_code
        self.assertNotEqual(code, other_code)
        self.assertEqual(len(PARENT_LINK_CODE_ALPHABET), len(set(PARENT_LINK_CODE_ALPHABET)))
        self.assertTrue(set(code).issubset(set(PARENT_LINK_CODE_ALPHABET)))

    def test_code_generation_retries_existing_code_collision(self):
        with patch(
            "accounts.models.generate_parent_link_code",
            side_effect=(self.parent_profile.link_code, "23456789"),
        ) as generate_code:
            other_parent = User.objects.create_user(
                email="collision-parent@example.com",
                role=User.Role.PARENT,
                password="Valid-password-123",
            )

        self.assertEqual(generate_code.call_count, 2)
        self.assertEqual(other_parent.parent_profile.link_code, "23456789")

    def test_dashboard_shows_code_only_to_verified_parent(self):
        self.client.force_login(self.parent)
        response = self.client.get(reverse("accounts:parent_dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            format_parent_link_code(self.parent_profile.link_code),
        )

        unverified_parent = User.objects.create_user(
            email="unverified-parent@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
        )
        unverified_code = unverified_parent.parent_profile.link_code
        self.client.force_login(unverified_parent)
        response = self.client.get(reverse("accounts:parent_dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, unverified_code)
        self.assertNotContains(response, "Regenerate code")

    def test_admin_displays_parent_code_read_only(self):
        admin = User.objects.create_superuser(
            email="admin@example.com",
            password="Valid-password-123",
        )
        self.client.force_login(admin)

        response = self.client.get(
            reverse(
                "admin:accounts_parentprofile_change",
                args=(self.parent_profile.pk,),
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.parent_profile.link_code)
        self.assertNotContains(response, 'name="link_code"')

    def test_only_verified_parent_can_regenerate_their_own_code(self):
        self.client.force_login(self.parent)
        confirm_url = reverse("accounts:confirm_parent_link_code_regeneration")
        regenerate_url = reverse("accounts:regenerate_parent_link_code")
        old_code = self.parent_profile.link_code

        self.assertEqual(self.client.get(regenerate_url).status_code, 405)
        self.assertEqual(self.client.get(confirm_url).status_code, 200)
        response = self.client.post(regenerate_url, {"confirm": "yes"})

        self.assertEqual(response.status_code, 302)
        self.parent_profile.refresh_from_db()
        self.assertNotEqual(self.parent_profile.link_code, old_code)
        self.assert_lookup_refused(old_code, ip="192.0.2.2")
        self.assertEqual(
            lookup_parent_by_code(
                self.parent_profile.link_code,
                self.requester,
                "192.0.2.3",
            ),
            self.parent_profile,
        )

        tutor = User.objects.create_user(
            email="tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        self.client.force_login(tutor)
        self.assertEqual(
            self.client.get(confirm_url).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(regenerate_url, {"confirm": "yes"}).status_code,
            403,
        )

        unverified_parent = User.objects.create_user(
            email="another-unverified-parent@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
        )
        unchanged_code = unverified_parent.parent_profile.link_code
        self.client.force_login(unverified_parent)
        self.assertEqual(self.client.get(confirm_url).status_code, 403)
        self.assertEqual(
            self.client.post(regenerate_url, {"confirm": "yes"}).status_code,
            403,
        )
        unverified_parent.parent_profile.refresh_from_db()
        self.assertEqual(unverified_parent.parent_profile.link_code, unchanged_code)

    def test_lookup_normalizes_case_spaces_and_hyphens(self):
        code = self.parent_profile.link_code
        supplied_code = f" {code[:4].lower()} - {code[4:].lower()} "

        self.assertEqual(
            lookup_parent_by_code(supplied_code, self.requester, "192.0.2.10"),
            self.parent_profile,
        )

    def test_lookup_ignores_inactive_and_unverified_parents(self):
        inactive_parent = User.objects.create_user(
            email="inactive@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
            is_active=False,
            email_verified_at=timezone.now(),
        )
        self.assert_lookup_refused(
            inactive_parent.parent_profile.link_code,
            ip="192.0.2.11",
        )

        unverified_parent = User.objects.create_user(
            email="not-verified@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
        )
        self.assert_lookup_refused(
            unverified_parent.parent_profile.link_code,
            ip="192.0.2.12",
        )

    def test_user_limit_refuses_valid_code_until_window_expires(self):
        now = timezone.now()
        for _ in range(5):
            with patch("accounts.services.timezone.now", return_value=now):
                self.assert_lookup_refused("INVALID1", ip="192.0.2.20")

        counter = ParentLinkLookupLimit.objects.get(
            scope=ParentLinkLookupLimit.Scope.USER,
            key=str(self.requester.pk),
        )
        self.assertEqual(counter.failures, 5)
        with patch("accounts.services.timezone.now", return_value=now):
            self.assert_lookup_refused(
                self.parent_profile.link_code,
                ip="192.0.2.20",
            )

        with patch(
            "accounts.services.timezone.now",
            return_value=now + timedelta(hours=1, seconds=1),
        ):
            self.assertEqual(
                lookup_parent_by_code(
                    self.parent_profile.link_code,
                    self.requester,
                    "192.0.2.20",
                ),
                self.parent_profile,
            )

    def test_ip_limit_is_shared_between_users_and_expires(self):
        now = timezone.now()
        for attempt in range(20):
            requester = User.objects.create_user(
                email=f"requester-{attempt}@example.com",
                role=User.Role.STUDENT,
                password="Valid-password-123",
            )
            with patch("accounts.services.timezone.now", return_value=now):
                self.assert_lookup_refused(
                    "INVALID1",
                    requester=requester,
                    ip="192.0.2.30",
                )

        self.assert_lookup_refused(
            self.parent_profile.link_code,
            requester=self.requester,
            ip="192.0.2.30",
        )
        with patch(
            "accounts.services.timezone.now",
            return_value=now + timedelta(hours=1, seconds=1),
        ):
            self.assertEqual(
                lookup_parent_by_code(
                    self.parent_profile.link_code,
                    self.requester,
                    "192.0.2.30",
                ),
                self.parent_profile,
            )
