import os
from io import BytesIO
import re
from datetime import date, datetime, timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.http import Http404, HttpResponse
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import get_resolver, reverse
from django.urls.resolvers import URLPattern, URLResolver
from django.utils import timezone
from django.views import View
from django.views.generic.detail import DetailView
from PIL import Image

from .forms import MAX_PROFILE_PICTURE_SIZE
from .permissions import (
    InteractionPermissionDenied,
    InteractionRequiredMixin,
    OwnershipRequiredMixin,
    RoleRequiredMixin,
    VerifiedEmailRequiredMixin,
    can_interact,
    interaction_required,
    role_required,
    verified_email_required,
)
from .models import (
    PARENT_LINK_CODE_ALPHABET,
    LegalAcceptance,
    ParentLinkLookupLimit,
    ParentLink,
    ParentProfile,
    StudentProfile,
)
from tutors.models import (
    BadgeType,
    Education,
    Subject,
    SubjectOffered,
    TutorProfile,
    TutorQualification,
    TutorBadge,
)
from .services import (
    ActiveParentLinkExists,
    ParentCodeLookupRefused,
    format_parent_link_code,
    get_approved_children,
    lookup_parent_by_code,
    request_parent_link,
    decide_parent_link,
)
from .verification import create_verification_token
from tutoring.urls import permission_denied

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
            "accept_legal": "on",
            "password": "Quiet-Mountain-78-Cloud!",
            "password_confirmation": "Quiet-Mountain-78-Cloud!",
        }
        data.update(overrides)
        return data

    def test_registration_links_role_selection_to_student_birth_date(self):
        response = self.client.get(reverse("accounts:register"))

        self.assertContains(
            response,
            'aria-controls="id_date_of_birth_group"',
        )
        self.assertContains(
            response,
            'id="id_date_of_birth_group" data-role-dependent="STUDENT"',
        )
        self.assertContains(response, "js/register.js")
        self.assertLess(
            response.content.index(b'id="id_password_confirmation"'),
            response.content.index(b'id="id_accept_legal"'),
        )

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
        self.assertTrue(
            LegalAcceptance.objects.filter(
                user=user,
                accepted_by=user,
                terms_version=settings.TERMS_VERSION,
                privacy_version=settings.PRIVACY_NOTICE_VERSION,
            ).exists()
        )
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

    def test_registration_requires_legal_acceptance(self):
        data = self.registration_data()
        data.pop("accept_legal")

        response = self.client.post(reverse("accounts:register"), data)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(email="casey@example.com").exists())
        self.assertEqual(len(mail.outbox), 0)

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

    def test_resend_prints_email_in_debug_console_when_eligible(self):
        user = self.create_unverified_user()
        user.email_verification_sent_at = timezone.now()
        user.save(update_fields=["email_verification_sent_at"])

        with (
            override_settings(
                DEBUG=True,
                EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend",
            ),
            patch("sys.stdout") as stdout,
        ):
            response = self.client.post(
                reverse("accounts:resend_verification"),
                {"email": user.email},
                follow=True,
            )

        output = "".join(
            str(call.args[0]) for call in stdout.write.call_args_list
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Verify your tutoring account", output)
        self.assertIn(user.email, output)
        self.assertIn("/accounts/verify/", output)

    def test_debug_resend_bypasses_cooldown(self):
        user = self.create_unverified_user()
        user.email_verification_sent_at = timezone.now()
        user.save(update_fields=["email_verification_sent_at"])

        with override_settings(DEBUG=True):
            response = self.client.post(
                reverse("accounts:resend_verification"),
                {"email": user.email},
                follow=True,
            )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "No verification email was sent.")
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


@interaction_required
def interaction_protected_view(request):
    return HttpResponse("interaction allowed")


class InteractionProtectedView(InteractionRequiredMixin, View):
    def get(self, request):
        return HttpResponse("interaction allowed")

    def post(self, request):
        return HttpResponse("interaction allowed")


class InteractionPermissionTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def create_student(self, email, date_of_birth=None, verified=True):
        user = User.objects.create_user(
            email=email,
            role=User.Role.STUDENT,
            password="Valid-password-123",
            email_verified_at=timezone.now() if verified else None,
        )
        user.student_profile.date_of_birth = date_of_birth
        user.student_profile.save(update_fields=("date_of_birth",))
        return user

    def create_parent(self, email, active=True, verified=True):
        return User.objects.create_user(
            email=email,
            role=User.Role.PARENT,
            password="Valid-password-123",
            is_active=active,
            email_verified_at=timezone.now() if verified else None,
        )

    def add_link(self, student, parent, status):
        return ParentLink.objects.create(
            student=student,
            parent=parent,
            status=status,
        )

    def test_adults_are_not_restricted_but_all_users_need_verified_email(self):
        adult = self.create_student("adult@example.com", date(1990, 1, 1))
        unverified_adult = self.create_student(
            "unverified-adult@example.com",
            date(1990, 1, 1),
            verified=False,
        )

        self.assertTrue(can_interact(adult))
        self.assertFalse(can_interact(unverified_adult))

    def test_day_before_and_on_eighteenth_birthday(self):
        day_before = self.create_student(
            "day-before@example.com",
            date(2008, 7, 1),
        )
        eighteenth_birthday = self.create_student(
            "eighteen@example.com",
            date(2008, 6, 30),
        )

        with patch(
            "accounts.models.timezone.localdate",
            return_value=date(2026, 6, 30),
        ):
            self.assertTrue(day_before.student_profile.is_minor)
            self.assertFalse(can_interact(day_before))
            self.assertFalse(eighteenth_birthday.student_profile.is_minor)
            self.assertTrue(can_interact(eighteenth_birthday))

    def test_approved_link_to_active_verified_parent_allows_minor(self):
        minor = self.create_student("minor@example.com", date(2012, 1, 1))
        parent = self.create_parent("parent@example.com")
        self.add_link(minor, parent, ParentLink.Status.APPROVED)

        self.assertTrue(can_interact(minor))

        parent.is_active = False
        parent.save(update_fields=("is_active",))
        self.assertFalse(can_interact(minor))

        parent.is_active = True
        parent.email_verified_at = None
        parent.save(update_fields=("is_active", "email_verified_at"))
        self.assertFalse(can_interact(minor))

    def test_pending_rejected_cancelled_and_ended_links_do_not_allow_minor(self):
        parent = self.create_parent("parent@example.com")
        for index, status in enumerate(
            (
                ParentLink.Status.PENDING,
                ParentLink.Status.REJECTED,
                ParentLink.Status.CANCELLED,
                ParentLink.Status.ENDED,
            )
        ):
            with self.subTest(status=status):
                student = self.create_student(
                    f"minor-{index}@example.com",
                    date(2012, 1, 1),
                )
                self.add_link(student, parent, status)
                self.assertFalse(can_interact(student))

    def test_missing_date_of_birth_is_minor_and_requires_a_parent_link(self):
        student = self.create_student("missing-dob@example.com")
        self.assertTrue(student.student_profile.is_minor)
        self.assertFalse(can_interact(student))

    def test_decorator_and_mixin_allow_adult_and_linked_minor(self):
        adult = self.create_student("adult@example.com", date(1990, 1, 1))
        minor = self.create_student("minor@example.com", date(2012, 1, 1))
        parent = self.create_parent("parent@example.com")
        self.add_link(minor, parent, ParentLink.Status.APPROVED)

        for user in (adult, minor):
            with self.subTest(user=user.email):
                request = self.factory.get("/test-interaction/")
                request.user = user
                self.assertEqual(
                    interaction_protected_view(request).status_code,
                    200,
                )

                request = self.factory.get("/test-interaction/")
                request.user = user
                self.assertEqual(
                    InteractionProtectedView.as_view()(request).status_code,
                    200,
                )

    def test_direct_post_is_refused_for_unlinked_minor(self):
        student = self.create_student("minor@example.com", date(2012, 1, 1))
        request = self.factory.post("/test-interaction/")
        request.user = student

        with self.assertRaises(InteractionPermissionDenied) as raised:
            interaction_protected_view(request)
        with self.assertRaises(InteractionPermissionDenied):
            InteractionProtectedView.as_view()(request)

        request._messages = []
        response = permission_denied(request, raised.exception)
        self.assertEqual(response.status_code, 403)
        self.assertIn(b"Action not allowed", response.content)
        self.assertContains(
            response,
            "need an approved link",
            status_code=403,
        )

    def test_dashboard_shows_parent_link_status_for_unlinked_minor(self):
        student = self.create_student("minor@example.com", date(2012, 1, 1))
        self.client.force_login(student)

        response = self.client.get(reverse("accounts:student_dashboard"))
        self.assertContains(response, "Parent link status: none.")
        self.assertContains(response, "Enter a parent code")

        parent = self.create_parent("parent@example.com")
        self.add_link(student, parent, ParentLink.Status.PENDING)
        response = self.client.get(reverse("accounts:student_dashboard"))
        self.assertContains(response, "Parent link status: pending.")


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

        response = self.client.get(reverse("accounts:password_change"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Account security")
        self.assertContains(response, "Password details")
        self.assertContains(response, "Back to your profile")
        self.assertContains(response, 'name="old_password"')
        self.assertContains(response, 'name="new_password1"')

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

        response = self.client.get(reset_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Reset your password")
        self.assertContains(response, "Send reset instructions")
        self.assertContains(response, "What happens next")
        self.assertContains(response, "Back to log in")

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
        override = override_settings(
            MEDIA_ROOT=self.media_directory.name,
            PRIVATE_MEDIA_ROOT=self.media_directory.name,
        )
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

    @override_settings(REQUIRE_CURRENT_LEGAL_ACCEPTANCE=False)
    def test_name_update_ignores_tampered_read_only_fields_and_shows_avatar(self):
        page = self.client.get(self.profile_url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "images/default-avatar.svg")
        self.assertContains(page, "Personal details")
        self.assertContains(page, "Account details")
        self.assertContains(page, "Download my data")
        self.assertContains(page, "Request account deletion")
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
    "accounts:profile_picture": "public",
    "accounts:terms": "public",
    "accounts:privacy": "public",
    "accounts:accept_legal": "authenticated",
    "accounts:child_legal_required": "authenticated",
    "accounts:accept_child_legal": "parent_consent",
    "accounts:export_data": "authenticated",
    "accounts:request_deletion": "authenticated",
    "accounts:review_deletion_request": "deletion_review",
    "accounts:withdraw_child_consent": "parent_consent",
    "accounts:check_email": "public",
    "accounts:verify_email": "public",
    "accounts:resend_verification": "public",
    "accounts:dashboard": "authenticated",
    "accounts:tutor_dashboard": User.Role.TUTOR,
    "accounts:student_dashboard": User.Role.STUDENT,
    "accounts:parent_dashboard": User.Role.PARENT,
    "accounts:parent_child_detail": "verified_parent",
    "accounts:confirm_parent_link_code_regeneration": "verified_parent",
    "accounts:regenerate_parent_link_code": "verified_parent",
    "accounts:request_parent_link": "student_action",
    "accounts:decide_parent_link": "parent_action",
    "accounts:cancel_parent_link": "student_action",
    "accounts:student_end_parent_link": "student_action",
    "accounts:keep_parent_access": "student_action",
    "accounts:parent_end_parent_link": "parent_action",
    "accounts:register_child": "verified_parent",
    "accounts:set_child_password": "public",
    "accounts:resend_child_setup_email": "parent_action",
    "tutors:edit_profile": User.Role.TUTOR,
    "tutors:education_add": User.Role.TUTOR,
    "tutors:education_edit": User.Role.TUTOR,
    "tutors:education_delete": User.Role.TUTOR,
    "tutors:qualification_add": User.Role.TUTOR,
    "tutors:qualification_edit": User.Role.TUTOR,
    "tutors:qualification_delete": User.Role.TUTOR,
    "tutors:qualification_certificate": "qualification_staff",
    "tutors:my_badges": User.Role.TUTOR,
    "tutors:badge_application_add": User.Role.TUTOR,
    "tutors:badge_application_withdraw": User.Role.TUTOR,
    "tutors:badge_evidence": "qualification_staff",
    "tutors:search": "public",
    "tutors:my_favourites": "authenticated",
    "tutors:toggle_favourite": "authenticated",
    "tutors:edit_availability": User.Role.TUTOR,
    "tutors:subject_offer_add": User.Role.TUTOR,
    "tutors:subject_offer_edit": User.Role.TUTOR,
    "tutors:subject_offer_delete": User.Role.TUTOR,
    "tutors:public_profile": "public",
    "bookings:request_lesson": "lesson_request",
    "bookings:lesson_detail": "lesson_detail",
    "bookings:lesson_requests": User.Role.TUTOR,
    "bookings:respond_to_lesson": "lesson_action",
    "bookings:my_schedule": "lesson_my",
    "bookings:my_lessons": "lesson_my",
    "bookings:cancel_lesson": "lesson_participant_action",
    "bookings:reschedule_lesson": "lesson_participant_action",
    "bookings:decide_reschedule": "lesson_participant_action",
    "bookings:withdraw_reschedule": "lesson_participant_action",
    "bookings:lesson_outcome": "lesson_outcome",
    "payments:list": "payment_list",
    "payments:earnings": User.Role.TUTOR,
    "payments:receipt": "payment_receipt",
    "payments:checkout": "payment_checkout",
    "payments:return": "authenticated",
    "payments:stripe_webhook": "public",
    "payments:stripe_refund": "payment_stripe_refund",
    "payments:record": "payment_action",
    "payments:refund": "payment_action",
    "payments:reverse": "payment_action",
    "notifications:list": "authenticated",
    "notifications:mark_read": "notification_action",
    "notifications:preferences": "authenticated",
    "community:report_tutor": "report_tutor",
    "community:report_person": "report_person",
    "community:contact": "public",
    "community:tutor_questions": "public",
    "community:messages": "authenticated",
    "community:conversation": "message_conversation",
    "community:start_tutor_conversation": "message_start",
    "community:start_student_conversation": "message_start",
    "community:report_message": "report_content",
    "community:reported_conversation": "report_conversation",
    "community:staff_reports": "review_reports",
    "community:hide_profile": "moderate_accounts",
    "community:moderate_account": "moderate_accounts",
    "community:report_question": "report_content",
    "community:report_review": "report_content",
    "community:report_comment": "report_content",
    "community:submit_review": "review_write",
    "community:edit_review": "review_owner_action",
    "community:delete_review": "review_owner_action",
    "community:add_review_comment": "community_reaction",
    "community:delete_comment": "comment_delete",
    "community:toggle_reaction": "community_reaction",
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
        student_profile = self.users["student"].student_profile
        today = timezone.localdate()
        student_profile.date_of_birth = date(today.year - 10, today.month, today.day)
        student_profile.save(update_fields=("date_of_birth",))
        ParentLink.objects.create(
            student=self.users["student"],
            parent=self.users["parent"],
            status=ParentLink.Status.APPROVED,
            decided_at=timezone.now(),
            consent_given_at=timezone.now(),
            consent_given_by=self.users["parent"],
        )
        self.education = Education.objects.create(
            tutor=self.users["tutor"].tutor_profile,
            school_name="Example University",
            qualification="Degree",
            start_date=date(2020, 9, 1),
        )
        self.subject = Subject.objects.create(name="Test Matrix Subject")
        self.qualification = TutorQualification.objects.create(
            tutor=self.users["tutor"].tutor_profile,
            subject=self.subject,
            level=TutorQualification.Level.GCSE,
        )
        self.subject_offer = SubjectOffered.objects.create(
            tutor=self.users["tutor"].tutor_profile,
            subject=self.subject,
            level="gcse",
            price_per_hour="25.00",
        )
        self.booking_tutor = User.objects.create_user(
            email="booking-matrix-tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        self.booking_tutor.tutor_profile.is_published = True
        self.booking_tutor.tutor_profile.save(update_fields=("is_published",))
        SubjectOffered.objects.create(
            tutor=self.booking_tutor.tutor_profile,
            subject=self.subject,
            level="gcse",
            price_per_hour="25.00",
        )
        self.badge_type = BadgeType.objects.create(
            code="MATRIX_BADGE",
            name="Matrix badge",
            description="Test badge.",
            evidence_guidance="Test guidance.",
        )
        self.badge_application = TutorBadge.objects.create(
            tutor=self.users["tutor"].tutor_profile,
            badge_type=self.badge_type,
        )
        self.badge_add_type = BadgeType.objects.create(
            code="MATRIX_ADD_BADGE",
            name="Matrix add badge",
            description="Test badge for application route.",
            evidence_guidance="Test guidance.",
        )

    def url_for(self, route_name):
        kwargs = {
            "accounts:password_reset_confirm": {
                "uidb64": "invalid",
                "token": "invalid-token",
            },
            "accounts:verify_email": {"token": "tampered"},
            "accounts:profile_picture": {
                "user_id": self.users["student"].pk,
            },
            "accounts:withdraw_child_consent": {
                "child_id": self.users["student"].pk,
            },
            "accounts:accept_child_legal": {
                "child_id": self.users["student"].pk,
            },
            "accounts:review_deletion_request": {"request_id": 999999},
            "accounts:decide_parent_link": {
                "link_id": 999999,
                "decision": "approved",
            },
            "accounts:cancel_parent_link": {"link_id": 999999},
            "accounts:student_end_parent_link": {"link_id": 999999},
            "accounts:parent_end_parent_link": {"link_id": 999999},
            "accounts:keep_parent_access": {"link_id": 999999},
            "accounts:parent_child_detail": {
                "profile_uuid": self.users["student"].student_profile.uuid,
            },
            "tutors:public_profile": {
                "public_id": self.users["tutor"].tutor_profile.public_id,
            },
            "bookings:request_lesson": {
                "tutor_public_id": self.booking_tutor.tutor_profile.public_id,
            },
            "bookings:lesson_detail": {"lesson_id": 999999},
            "bookings:respond_to_lesson": {
                "lesson_id": 999999,
                "decision": "accept",
            },
            "bookings:cancel_lesson": {"lesson_id": 999999},
            "bookings:reschedule_lesson": {"lesson_id": 999999},
            "bookings:lesson_outcome": {"lesson_id": 999999},
            "payments:record": {"lesson_id": 999999},
            "payments:receipt": {"entry_id": 999999},
            "payments:checkout": {"lesson_id": 999999},
            "payments:stripe_refund": {"checkout_id": 999999},
            "payments:refund": {"lesson_id": 999999},
            "payments:reverse": {"entry_id": 999999},
            "notifications:mark_read": {"notification_id": 999999},
            "community:report_tutor": {
                "public_id": self.booking_tutor.tutor_profile.public_id,
            },
            "community:report_person": {
                "user_id": self.users["student"].pk,
            },
            "community:tutor_questions": {
                "public_id": self.booking_tutor.tutor_profile.public_id,
            },
            "community:report_question": {"question_id": 999999},
            "community:report_review": {"review_id": 999999},
            "community:report_comment": {"comment_id": 999999},
            "community:conversation": {"conversation_id": 999999},
            "community:start_tutor_conversation": {
                "public_id": "00000000-0000-0000-0000-000000000001",
            },
            "community:start_student_conversation": {"student_id": 999999},
            "community:report_message": {"message_id": 999999},
            "community:reported_conversation": {"report_id": 999999},
            "community:submit_review": {
                "public_id": self.booking_tutor.tutor_profile.public_id,
            },
            "community:edit_review": {"review_id": 999999},
            "community:delete_review": {"review_id": 999999},
            "community:add_review_comment": {"review_id": 999999},
            "community:delete_comment": {"comment_id": 999999},
            "community:toggle_reaction": {
                "target_type": "question",
                "target_id": 999999,
            },
            "community:hide_profile": {
                "profile_id": self.booking_tutor.tutor_profile.pk,
            },
            "community:moderate_account": {
                "user_id": self.users["student"].pk,
                "action": "suspend",
            },
            "bookings:decide_reschedule": {
                "reschedule_id": 999999,
                "decision": "accept",
            },
            "bookings:withdraw_reschedule": {"reschedule_id": 999999},
            "tutors:toggle_favourite": {
                "tutor_id": self.users["tutor"].tutor_profile.pk,
            },
            "tutors:education_edit": {"education_id": self.education.pk},
            "tutors:education_delete": {"education_id": self.education.pk},
            "tutors:qualification_edit": {
                "qualification_id": self.qualification.pk,
            },
            "tutors:qualification_delete": {
                "qualification_id": self.qualification.pk,
            },
            "tutors:qualification_certificate": {
                "qualification_id": self.qualification.pk,
            },
            "tutors:badge_application_add": {
                "badge_type_id": self.badge_add_type.pk,
            },
            "tutors:badge_application_withdraw": {
                "badge_id": self.badge_application.pk,
            },
            "tutors:badge_evidence": {
                "badge_id": self.badge_application.pk,
            },
            "tutors:subject_offer_edit": {"offer_id": self.subject_offer.pk},
            "tutors:subject_offer_delete": {"offer_id": self.subject_offer.pk},
            "accounts:set_child_password": {
                "uidb64": "invalid",
                "token": "invalid-token",
            },
            "accounts:resend_child_setup_email": {"child_id": 999999},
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
        if route_name == "accounts:request_parent_link":
            return self.client.post(url, {"code": "INVALID1"})
        if route_name == "tutors:education_delete":
            return self.client.post(url, {"confirm_delete": "on"})
        if route_name == "tutors:qualification_delete":
            return self.client.post(url, {"confirm_delete": "on"})
        if route_name == "tutors:subject_offer_delete":
            return self.client.post(url, {"confirm_delete": "on"})
        if route_name == "tutors:toggle_favourite":
            return self.client.post(
                url,
                {"action": "add", "next": reverse("tutors:search")},
            )
        if route_name == "community:delete_comment":
            return self.client.post(url)
        if route_name == "community:submit_review":
            return self.client.post(url, {"rating": "5", "text": "Good tutor."})
        if route_name in {
            "community:edit_review",
            "community:delete_review",
        }:
            return self.client.post(url, {"rating": "5", "text": "Updated review."})
        if route_name == "community:add_review_comment":
            return self.client.post(url, {"body": "A review comment."})
        if route_name in {
            "community:toggle_reaction",
            "community:add_review_comment",
        }:
            return self.client.post(
                url,
                {
                    "reaction": "LIKE",
                    "next": reverse("community:contact"),
                },
            )
        if route_name in {
            "accounts:decide_parent_link",
            "accounts:cancel_parent_link",
            "accounts:student_end_parent_link",
            "accounts:keep_parent_access",
            "accounts:parent_end_parent_link",
            "accounts:resend_child_setup_email",
        }:
            return self.client.post(url)
        if route_name in {
            "payments:checkout",
            "payments:stripe_refund",
        }:
            return self.client.post(url, {"confirm": "on"})
        if route_name == "notifications:mark_read":
            return self.client.post(url)
        if route_name in {
            "payments:record",
            "payments:refund",
            "payments:reverse",
        }:
            return self.client.post(url, {"confirm": "on", "method": "CASH"})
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
                    elif policy in {"student_action", "parent_action"}:
                        expected_user = (
                            "student" if policy == "student_action" else "parent"
                        )
                        if user_kind == expected_user:
                            expected_status = (
                                302
                                if route_name == "accounts:request_parent_link"
                                else 404
                            )
                            self.assertEqual(response.status_code, expected_status)
                        else:
                            self.assertEqual(response.status_code, 403)
                    elif policy == "qualification_staff":
                        expected_status = 404 if user_kind == "admin" else 403
                        self.assertEqual(response.status_code, expected_status)
                    elif policy == "lesson_request":
                        expected_status = 200 if user_kind == "parent" else 403
                        self.assertEqual(
                            response.status_code,
                            expected_status,
                            response.content[:1000],
                        )
                    elif policy == "lesson_detail":
                        self.assertEqual(response.status_code, 404)
                    elif policy == "lesson_action":
                        expected_status = 404 if user_kind == "tutor" else 403
                        self.assertEqual(response.status_code, expected_status)
                    elif policy == "lesson_outcome":
                        self.assertEqual(response.status_code, 404)
                    elif policy == "payment_list":
                        expected_status = (
                            403
                            if user_kind in {"unverified", "student"}
                            else 200
                        )
                        self.assertEqual(response.status_code, expected_status)
                    elif policy == "payment_receipt":
                        self.assertEqual(response.status_code, 404)
                    elif policy == "payment_action":
                        expected_status = (
                            302
                            if route_name == "payments:reverse"
                            and user_kind in {"tutor", "admin"}
                            else 404
                        )
                        self.assertEqual(response.status_code, expected_status)
                    elif policy == "payment_checkout":
                        self.assertEqual(response.status_code, 404)
                    elif policy == "payment_stripe_refund":
                        expected_status = (
                            302 if user_kind == "admin" else 404
                        )
                        self.assertEqual(response.status_code, expected_status)
                    elif policy == "notification_action":
                        self.assertEqual(response.status_code, 404)
                    elif policy == "report_tutor":
                        self.assertEqual(response.status_code, 200)
                    elif policy == "report_person":
                        self.assertEqual(response.status_code, 403)
                    elif policy == "report_content":
                        self.assertEqual(response.status_code, 404)
                    elif policy in {"message_conversation", "message_start"}:
                        self.assertEqual(response.status_code, 404)
                    elif policy == "report_conversation":
                        expected_status = 404 if user_kind == "admin" else 403
                        self.assertEqual(response.status_code, expected_status)
                    elif policy == "review_write":
                        expected_status = (
                            403
                            if user_kind in {"unverified", "unverified_parent"}
                            else 302
                        )
                        self.assertEqual(response.status_code, expected_status)
                    elif policy == "review_owner_action":
                        self.assertEqual(response.status_code, 404)
                    elif policy == "comment_delete":
                        self.assertEqual(response.status_code, 404)
                    elif policy == "community_reaction":
                        expected_status = (
                            403
                            if user_kind in {"unverified", "unverified_parent"}
                            else 404
                        )
                        self.assertEqual(response.status_code, expected_status)
                    elif policy == "deletion_review":
                        expected_status = 404 if user_kind == "admin" else 403
                        self.assertEqual(response.status_code, expected_status)
                    elif policy == "parent_consent":
                        expected_status = 200 if user_kind == "parent" else 403
                        self.assertEqual(response.status_code, expected_status)
                    elif policy in {"review_reports", "moderate_accounts"}:
                        expected_status = 200 if user_kind == "admin" else 403
                        self.assertEqual(response.status_code, expected_status)
                    elif policy == "lesson_participant_action":
                        self.assertEqual(response.status_code, 404)
                    elif policy == "lesson_my":
                        expected_status = (
                            200
                            if user_kind
                            in {
                                "unverified",
                                "unverified_parent",
                                "tutor",
                                "student",
                                "parent",
                            }
                            else 403
                        )
                        self.assertEqual(response.status_code, expected_status)
                    elif (
                        route_name
                        in {
                            "tutors:education_delete",
                            "tutors:qualification_delete",
                            "tutors:subject_offer_delete",
                        }
                        and user_kind == "tutor"
                    ):
                        self.assertEqual(response.status_code, 302)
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
        self.assertContains(response, "Verify your email to manage parent links")
        self.assertContains(response, "Resend verification email")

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
        confirm_response = self.client.get(confirm_url)
        self.assertEqual(confirm_response.status_code, 200)
        self.assertContains(confirm_response, "What happens when you regenerate it")
        self.assertContains(
            confirm_response,
            "Existing parent-student links will remain unchanged.",
        )
        self.assertContains(confirm_response, "Keep current code")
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


class ParentLinkWorkflowTests(TestCase):
    def setUp(self):
        self.parent = self.create_parent("parent")
        self.other_parent = self.create_parent("other-parent")
        self.student = self.create_student("student", date(2000, 1, 1))
        self.other_student = self.create_student("other-student", date(2000, 1, 1))

    def create_parent(self, local_part):
        return User.objects.create_user(
            email=f"{local_part}@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
            first_name=local_part.title(),
            last_name="Parent",
            email_verified_at=timezone.now(),
        )

    def create_student(self, local_part, date_of_birth):
        user = User.objects.create_user(
            email=f"{local_part}@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
            first_name=local_part.title(),
            last_name="Student",
            email_verified_at=timezone.now(),
        )
        profile = user.student_profile
        profile.date_of_birth = date_of_birth
        profile.save(update_fields=("date_of_birth",))
        return user

    def make_link(
        self,
        student=None,
        parent=None,
        status=ParentLink.Status.PENDING,
        adult_consent_at=None,
    ):
        return ParentLink.objects.create(
            student=student or self.student,
            parent=parent or self.parent,
            status=status,
            decided_at=timezone.now() if status != ParentLink.Status.PENDING else None,
            adult_consent_at=adult_consent_at,
        )

    def test_student_requests_link_and_parent_approves_idempotently(self):
        self.client.force_login(self.student)
        request_url = reverse("accounts:request_parent_link")
        response = self.client.post(
            request_url,
            {"code": self.parent.parent_profile.link_code.lower()},
        )
        self.assertEqual(response.status_code, 302)

        link = ParentLink.objects.get(student=self.student)
        self.assertEqual(link.parent, self.parent)
        self.assertEqual(link.status, ParentLink.Status.PENDING)
        self.client.post(
            request_url,
            {"code": self.parent.parent_profile.link_code},
        )
        self.assertEqual(ParentLink.objects.filter(student=self.student).count(), 1)

        self.client.force_login(self.parent)
        dashboard = self.client.get(reverse("accounts:parent_dashboard"))
        self.assertContains(dashboard, self.student.public_name)
        self.assertNotContains(dashboard, self.student.email)
        decision_url = reverse(
            "accounts:decide_parent_link",
            args=(link.pk, ParentLink.Status.APPROVED),
        )
        response = self.client.post(decision_url)
        self.assertEqual(response.status_code, 302)
        link.refresh_from_db()
        self.assertEqual(link.status, ParentLink.Status.APPROVED)
        self.assertIsNotNone(link.decided_at)
        original_decided_at = link.decided_at
        self.client.post(decision_url)
        link.refresh_from_db()
        self.assertEqual(link.decided_at, original_decided_at)

    def test_parent_can_reject_and_student_can_cancel_pending_request(self):
        rejected_link = self.make_link(student=self.student)
        self.client.force_login(self.parent)
        response = self.client.post(
            reverse(
                "accounts:decide_parent_link",
                args=(rejected_link.pk, ParentLink.Status.REJECTED),
            )
        )
        self.assertEqual(response.status_code, 302)
        rejected_link.refresh_from_db()
        self.assertEqual(rejected_link.status, ParentLink.Status.REJECTED)
        self.assertIsNotNone(rejected_link.decided_at)

        cancelled_link = self.make_link(student=self.other_student)
        self.client.force_login(self.other_student)
        cancel_url = reverse(
            "accounts:cancel_parent_link",
            args=(cancelled_link.pk,),
        )
        response = self.client.post(cancel_url)
        self.assertEqual(response.status_code, 302)
        cancelled_link.refresh_from_db()
        self.assertEqual(cancelled_link.status, ParentLink.Status.CANCELLED)
        self.assertIsNotNone(cancelled_link.decided_at)
        self.client.post(cancel_url)
        cancelled_link.refresh_from_db()
        self.assertEqual(cancelled_link.status, ParentLink.Status.CANCELLED)

    def test_wrong_parent_and_student_receive_404(self):
        link = self.make_link()
        self.client.force_login(self.other_parent)
        response = self.client.post(
            reverse(
                "accounts:decide_parent_link",
                args=(link.pk, ParentLink.Status.APPROVED),
            )
        )
        self.assertEqual(response.status_code, 404)

        self.client.force_login(self.other_student)
        response = self.client.post(
            reverse("accounts:cancel_parent_link", args=(link.pk,))
        )
        self.assertEqual(response.status_code, 404)

    def test_second_parent_is_blocked_with_same_generic_error(self):
        self.client.force_login(self.student)
        request_url = reverse("accounts:request_parent_link")
        self.client.post(
            request_url,
            {"code": self.parent.parent_profile.link_code},
        )
        response = self.client.post(
            request_url,
            {"code": self.other_parent.parent_profile.link_code},
            follow=True,
        )

        self.assertContains(
            response,
            "We couldn't send a link request. Check the code or try again later.",
            html=True,
        )
        self.assertEqual(ParentLink.objects.filter(student=self.student).count(), 1)
        self.assertEqual(
            ParentLink.objects.get(student=self.student).parent,
            self.parent,
        )

    def test_minor_cannot_end_link_but_adult_and_parent_can(self):
        minor = self.create_student(
            "minor",
            timezone.localdate() - timedelta(days=17 * 365),
        )
        minor_link = self.make_link(student=minor, status=ParentLink.Status.APPROVED)
        self.client.force_login(minor)
        response = self.client.post(
            reverse("accounts:student_end_parent_link", args=(minor_link.pk,))
        )
        self.assertEqual(response.status_code, 403)

        self.client.force_login(self.parent)
        response = self.client.post(
            reverse("accounts:parent_end_parent_link", args=(minor_link.pk,))
        )
        self.assertEqual(response.status_code, 403)
        minor_link.refresh_from_db()
        self.assertEqual(minor_link.status, ParentLink.Status.APPROVED)

        student_link = self.make_link(
            student=self.student,
            parent=self.other_parent,
            status=ParentLink.Status.APPROVED,
        )
        self.client.force_login(self.student)
        response = self.client.post(
            reverse("accounts:student_end_parent_link", args=(student_link.pk,))
        )
        self.assertEqual(response.status_code, 302)
        student_link.refresh_from_db()
        self.assertEqual(student_link.status, ParentLink.Status.ENDED)
        self.assertIsNotNone(student_link.ended_at)

        parent_link = self.make_link(
            student=self.other_student,
            status=ParentLink.Status.APPROVED,
            adult_consent_at=timezone.now(),
        )
        self.client.force_login(self.parent)
        response = self.client.post(
            reverse("accounts:parent_end_parent_link", args=(parent_link.pk,))
        )
        self.assertEqual(response.status_code, 302)
        parent_link.refresh_from_db()
        self.assertEqual(parent_link.status, ParentLink.Status.ENDED)

    def test_approved_children_helper_returns_only_approved_students(self):
        self.make_link(
            student=self.student,
            status=ParentLink.Status.APPROVED,
            adult_consent_at=timezone.now(),
        )
        self.make_link(student=self.other_student, status=ParentLink.Status.REJECTED)

        self.assertEqual(
            list(get_approved_children(self.parent)),
            [self.student],
        )


class ParentChildAccountTests(TestCase):
    def setUp(self):
        self.parent = User.objects.create_user(
            email="parent@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        self.client.force_login(self.parent)

    def child_birth_date(self, age):
        today = timezone.localdate()
        try:
            return today.replace(year=today.year - age)
        except ValueError:
            return date(today.year - age, 2, 28)

    def registration_data(self, **overrides):
        data = {
            "first_name": "Casey",
            "last_name": "Parent",
            "email": "casey@example.com",
            "date_of_birth": self.child_birth_date(10).isoformat(),
            "consent": "on",
            "accept_child_legal": "on",
        }
        data.update(overrides)
        return data

    def register_child(self, data=None):
        return self.client.post(
            reverse("accounts:register_child"),
            data or self.registration_data(),
        )

    def test_registration_page_explains_setup_email_and_consent(self):
        response = self.client.get(reverse("accounts:register_child"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "What happens next")
        self.assertContains(response, "The child uses that link to set a password")
        self.assertContains(response, "Use an email address your child can access")
        self.assertContains(response, reverse("accounts:terms"))
        self.assertContains(response, reverse("accounts:privacy"))
        self.assertContains(response, "Create account and send setup link")

    def test_parent_creates_child_with_consent_and_setup_email(self):
        response = self.register_child()
        self.assertRedirects(response, reverse("accounts:parent_dashboard"))

        child = User.objects.get(email="casey@example.com")
        profile = child.student_profile
        link = ParentLink.objects.get(student=child, parent=self.parent)
        self.assertEqual(child.role, User.Role.STUDENT)
        self.assertFalse(child.has_usable_password())
        self.assertIsNone(child.email_verified_at)
        self.assertEqual(profile.date_of_birth, self.child_birth_date(10))
        self.assertEqual(link.status, ParentLink.Status.APPROVED)
        self.assertEqual(link.consent_given_by, self.parent)
        acceptance = LegalAcceptance.objects.get(user=child)
        self.assertEqual(acceptance.accepted_by, self.parent)
        self.assertEqual(acceptance.terms_version, settings.TERMS_VERSION)
        self.assertIsNotNone(link.consent_given_at)
        self.assertEqual(link.decided_at, link.consent_given_at)
        self.assertEqual(link.setup_email_sent_at, link.consent_given_at)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [child.email])

    def test_child_setup_sets_password_verifies_email_and_link_is_single_use(self):
        self.register_child()
        setup_url = mail.outbox[0].body.splitlines()[-1]
        response = self.client.get(setup_url)
        self.assertEqual(response.status_code, 200)

        response = self.client.post(
            setup_url,
            {
                "new_password1": "Difficult-Child-Password-928!",
                "new_password2": "Difficult-Child-Password-928!",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "accounts/child_setup_success.html")
        child = User.objects.get(email="casey@example.com")
        self.assertTrue(child.has_usable_password())
        self.assertTrue(child.check_password("Difficult-Child-Password-928!"))
        self.assertIsNotNone(child.email_verified_at)
        self.assertEqual(response.wsgi_request.user, self.parent)
        self.assertEqual(self.client.get(setup_url).status_code, 400)

    def test_expired_child_setup_link_is_rejected(self):
        self.register_child()
        setup_url = mail.outbox[0].body.splitlines()[-1]
        expired_now = datetime.now() + timedelta(days=4)
        with patch(
            "django.contrib.auth.tokens.PasswordResetTokenGenerator._now",
            return_value=expired_now,
        ):
            response = self.client.get(setup_url)
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(User.objects.get(email="casey@example.com").email_verified_at)

    def test_missing_consent_age_limit_and_duplicate_email_are_rejected(self):
        cases = (
            self.registration_data(consent=""),
            self.registration_data(accept_child_legal=""),
            self.registration_data(
                email="thirteen@example.com",
                date_of_birth=self.child_birth_date(13).isoformat(),
            ),
            self.registration_data(email=self.parent.email),
        )
        for data in cases:
            with self.subTest(data=data):
                response = self.register_child(data)
                self.assertEqual(response.status_code, 200)
                self.assertFalse(
                    User.objects.filter(email__iexact=data["email"]).exclude(
                        pk=self.parent.pk
                    ).exists()
                )
        self.assertEqual(len(mail.outbox), 0)

    def test_parent_can_resend_setup_email_after_cooldown_only(self):
        self.register_child()
        child = User.objects.get(email="casey@example.com")
        link = ParentLink.objects.get(student=child, parent=self.parent)
        resend_url = reverse(
            "accounts:resend_child_setup_email",
            args=(child.pk,),
        )

        response = self.client.post(resend_url)
        self.assertRedirects(response, reverse("accounts:parent_dashboard"))
        self.assertEqual(len(mail.outbox), 1)

        link.setup_email_sent_at = timezone.now() - timedelta(minutes=6)
        link.save(update_fields=("setup_email_sent_at",))
        self.client.post(resend_url)
        self.assertEqual(len(mail.outbox), 2)

        other_parent = User.objects.create_user(
            email="other-parent@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        self.client.force_login(other_parent)
        self.assertEqual(self.client.post(resend_url).status_code, 404)


class ParentDashboardChildrenTests(TestCase):
    def setUp(self):
        self.parent = User.objects.create_user(
            email="parent@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        self.client.force_login(self.parent)

    def create_child(
        self,
        local_part,
        date_of_birth,
        parent=None,
        status=ParentLink.Status.APPROVED,
        linked_at=None,
        picture=None,
        adult_consent_at=None,
    ):
        child = User.objects.create_user(
            email=f"{local_part}@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
            first_name=local_part.title(),
            last_name="Child",
        )
        profile = child.student_profile
        profile.date_of_birth = date_of_birth
        profile.save(update_fields=("date_of_birth",))
        if picture:
            child.picture = picture
            child.save(update_fields=("picture",))
        link = ParentLink.objects.create(
            student=child,
            parent=parent or self.parent,
            status=status,
            decided_at=linked_at or (
                timezone.now()
                if status == ParentLink.Status.APPROVED
                else None
            ),
            adult_consent_at=adult_consent_at,
        )
        return child, link

    def child_url(self, child):
        return reverse(
            "accounts:parent_child_detail",
            args=(child.student_profile.uuid,),
        )

    def test_dashboard_empty_state_and_code_when_parent_has_no_children(self):
        response = self.client.get(reverse("accounts:parent_dashboard"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No children linked yet")
        self.assertContains(
            response,
            format_parent_link_code(self.parent.parent_profile.link_code),
        )
        self.assertContains(response, "Share your link code")
        self.assertContains(response, "Register a child under 13")
        self.assertContains(response, "parent-dashboard-header")
        self.assertContains(response, "parent-link-code-panel")

    def test_dashboard_lists_one_and_several_children_with_pictures_and_age(self):
        minor, _ = self.create_child(
            "minor",
            date(2012, 1, 1),
            picture="profile_pictures/minor.jpg",
        )
        response = self.client.get(reverse("accounts:parent_dashboard"))

        self.assertContains(response, minor.get_full_name())
        self.assertContains(response, "Minor")
        self.assertContains(
            response,
            reverse("accounts:profile_picture", args=(minor.pk,)),
        )
        self.assertContains(response, str(minor.student_profile.uuid))

        adult, _ = self.create_child(
            "adult",
            date(1990, 1, 1),
            adult_consent_at=timezone.now(),
        )
        another_minor, _ = self.create_child("another", date(2013, 5, 1))
        response = self.client.get(reverse("accounts:parent_dashboard"))

        self.assertContains(response, adult.get_full_name())
        self.assertContains(response, another_minor.get_full_name())
        self.assertContains(response, "Adult")
        self.assertContains(response, "images/default-avatar.svg")
        self.assertNotContains(response, "No children linked yet")

    def test_child_page_is_read_only_and_shows_account_and_link_details(self):
        linked_at = timezone.make_aware(datetime(2024, 5, 6, 12, 0))
        child, _ = self.create_child(
            "casey",
            date(2000, 1, 1),
            linked_at=linked_at,
            adult_consent_at=timezone.now(),
        )

        with patch(
            "accounts.models.timezone.localdate",
            return_value=date(2026, 12, 25),
        ):
            response = self.client.get(self.child_url(child))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, child.get_full_name())
        self.assertContains(response, child.email)
        self.assertContains(response, "1 January 2000")
        self.assertContains(response, "26")
        self.assertContains(response, "6 May 2024")
        self.assertContains(response, "Schedule")
        self.assertContains(response, "Lessons")
        self.assertContains(response, "Payments")
        self.assertContains(response, "View upcoming schedule")
        self.assertContains(response, "View past lessons")
        self.assertContains(response, "View payments")
        self.assertNotContains(response, "Coming later.")
        self.assertNotContains(response, "Edit child")

    def test_child_page_returns_404_for_other_parent_and_nonapproved_statuses(self):
        other_parent = User.objects.create_user(
            email="other-parent@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        other_child, _ = self.create_child(
            "other",
            date(2012, 1, 1),
            parent=other_parent,
        )
        self.assertEqual(self.client.get(self.child_url(other_child)).status_code, 404)

        for index, status in enumerate(
            (
                ParentLink.Status.PENDING,
                ParentLink.Status.REJECTED,
                ParentLink.Status.CANCELLED,
                ParentLink.Status.ENDED,
            )
        ):
            with self.subTest(status=status):
                child, _ = self.create_child(
                    f"status-{index}",
                    date(2012, 1, 1),
                    status=status,
                )
                self.assertEqual(self.client.get(self.child_url(child)).status_code, 404)

    def test_ending_link_while_parent_is_logged_in_revokes_child_page(self):
        child, link = self.create_child("ending", date(2012, 1, 1))
        self.assertEqual(self.client.get(self.child_url(child)).status_code, 200)

        link.status = ParentLink.Status.ENDED
        link.ended_at = timezone.now()
        link.save(update_fields=("status", "ended_at", "updated_at"))
        self.assertEqual(self.client.get(self.child_url(child)).status_code, 404)

    def test_students_tutors_unverified_and_inactive_parents_are_refused(self):
        child, _ = self.create_child("owned", date(2012, 1, 1))
        url = self.child_url(child)
        for role in (User.Role.STUDENT, User.Role.TUTOR):
            user = User.objects.create_user(
                email=f"{role.lower()}@example.com",
                role=role,
                password="Valid-password-123",
                email_verified_at=timezone.now(),
            )
            with self.subTest(role=role):
                self.client.force_login(user)
                self.assertEqual(self.client.get(url).status_code, 403)

        unverified_parent = User.objects.create_user(
            email="unverified@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
        )
        self.client.force_login(unverified_parent)
        self.assertEqual(self.client.get(url).status_code, 403)

        self.parent.is_active = False
        self.parent.save(update_fields=("is_active",))
        self.client.force_login(self.parent)
        self.assertNotEqual(self.client.get(url).status_code, 200)

    def test_dashboard_query_count_does_not_grow_with_child_count(self):
        self.create_child("first", date(2012, 1, 1))
        with CaptureQueriesContext(connection) as one_child_queries:
            self.client.get(reverse("accounts:parent_dashboard"))

        for index in range(5):
            self.create_child(f"extra-{index}", date(2012, 1, 1))

        with CaptureQueriesContext(connection) as many_children_queries:
            self.client.get(reverse("accounts:parent_dashboard"))

        self.assertEqual(len(one_child_queries), len(many_children_queries))


class AdultParentAccessTests(TestCase):
    def create_parent(self, email="parent@example.com"):
        return User.objects.create_user(
            email=email,
            role=User.Role.PARENT,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )

    def create_student(self, email, date_of_birth):
        student = User.objects.create_user(
            email=email,
            role=User.Role.STUDENT,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        profile = student.student_profile
        profile.date_of_birth = date_of_birth
        profile.save(update_fields=("date_of_birth",))
        return student

    def create_link(self, student, parent, status=ParentLink.Status.APPROVED):
        return ParentLink.objects.create(
            student=student,
            parent=parent,
            status=status,
            decided_at=(
                timezone.now()
                if status != ParentLink.Status.PENDING
                else None
            ),
        )

    def test_parent_access_lapses_before_on_and_after_eighteenth_birthday(self):
        parent = self.create_parent()
        student = self.create_student(
            "student@example.com",
            date(2008, 6, 29),
        )
        self.create_link(student, parent)

        with patch(
            "accounts.services.timezone.localdate",
            return_value=date(2026, 6, 28),
        ):
            self.assertIn(student, get_approved_children(parent))
        with patch(
            "accounts.services.timezone.localdate",
            return_value=date(2026, 6, 29),
        ):
            self.assertNotIn(student, get_approved_children(parent))
        with patch(
            "accounts.services.timezone.localdate",
            return_value=date(2026, 6, 30),
        ):
            self.assertNotIn(student, get_approved_children(parent))

    def test_february_29_birthday_lapses_on_march_first_in_nonleap_year(self):
        parent = self.create_parent()
        student = self.create_student(
            "leap-day@example.com",
            date(2008, 2, 29),
        )
        self.create_link(student, parent)

        with patch(
            "accounts.services.timezone.localdate",
            return_value=date(2026, 2, 28),
        ):
            self.assertIn(student, get_approved_children(parent))
        with patch(
            "accounts.services.timezone.localdate",
            return_value=date(2026, 3, 1),
        ):
            self.assertNotIn(student, get_approved_children(parent))

    def test_request_at_seventeen_stays_lapsed_when_approved_at_eighteen(self):
        parent = self.create_parent()
        student = self.create_student(
            "seventeen@example.com",
            date(2008, 6, 29),
        )
        with patch(
            "accounts.services.timezone.localdate",
            return_value=date(2026, 6, 28),
        ):
            link = request_parent_link(student, parent)
        self.assertIsNone(link.adult_consent_at)

        with patch(
            "accounts.services.timezone.localdate",
            return_value=date(2026, 6, 29),
        ):
            decide_parent_link(link, ParentLink.Status.APPROVED)
            self.assertNotIn(student, get_approved_children(parent))

        link.refresh_from_db()
        self.assertIsNone(link.adult_consent_at)

    def test_adult_initiated_link_records_consent_and_preserves_parent_access(self):
        parent = self.create_parent()
        student = self.create_student(
            "adult@example.com",
            date(2008, 6, 29),
        )
        with patch(
            "accounts.services.timezone.localdate",
            return_value=date(2026, 6, 29),
        ):
            link = request_parent_link(student, parent)
            self.assertIsNotNone(link.adult_consent_at)
            decide_parent_link(link, ParentLink.Status.APPROVED)
            self.assertIn(student, get_approved_children(parent))

    def test_student_can_keep_then_end_access_and_parent_cannot_keep(self):
        parent = self.create_parent()
        student = self.create_student(
            "adult@example.com",
            date(2008, 6, 29),
        )
        link = self.create_link(student, parent)
        keep_url = reverse("accounts:keep_parent_access", args=(link.pk,))
        detail_url = reverse(
            "accounts:parent_child_detail",
            args=(student.student_profile.uuid,),
        )
        self.client.force_login(student)

        with patch(
            "accounts.services.timezone.localdate",
            return_value=date(2026, 6, 29),
        ):
            dashboard = self.client.get(reverse("accounts:student_dashboard"))
            self.assertContains(dashboard, "Keep parent access")
            self.assertContains(dashboard, "date of birth, age")
            self.assertContains(dashboard, "They cannot edit your account")

        self.client.force_login(parent)
        with patch(
            "accounts.services.timezone.localdate",
            return_value=date(2026, 6, 29),
        ):
            self.assertEqual(self.client.get(detail_url).status_code, 404)
            self.assertEqual(self.client.post(keep_url).status_code, 403)

        self.client.force_login(student)
        response = self.client.post(keep_url)
        self.assertRedirects(response, reverse("accounts:student_dashboard"))
        link.refresh_from_db()
        self.assertIsNotNone(link.adult_consent_at)

        self.client.force_login(parent)
        with patch(
            "accounts.services.timezone.localdate",
            return_value=date(2026, 6, 29),
        ):
            self.assertEqual(self.client.get(detail_url).status_code, 200)

        self.client.force_login(student)
        end_url = reverse("accounts:student_end_parent_link", args=(link.pk,))
        self.assertEqual(self.client.post(end_url).status_code, 302)
        link.refresh_from_db()
        self.assertEqual(link.status, ParentLink.Status.ENDED)

        self.client.force_login(parent)
        self.assertEqual(self.client.get(detail_url).status_code, 404)

    def test_lapse_notification_command_sends_once_to_student_and_parent(self):
        parent = self.create_parent()
        student = self.create_student(
            "adult@example.com",
            date(2008, 6, 29),
        )
        link = self.create_link(student, parent)

        with self.captureOnCommitCallbacks(execute=True):
            with patch(
                "accounts.models.timezone.localdate",
                return_value=date(2026, 6, 29),
            ):
                call_command("notify_lapsed_parent_links", verbosity=0)
                call_command("notify_lapsed_parent_links", verbosity=0)

        self.assertEqual(len(mail.outbox), 2)
        self.assertCountEqual(
            [message.to[0] for message in mail.outbox],
            [student.email, parent.email],
        )
        for message in mail.outbox:
            self.assertIn("/notifications/", message.body)
            self.assertNotIn(student.email, message.body)
            self.assertNotIn(parent.email, message.body)
        link.refresh_from_db()
        self.assertIsNotNone(link.adult_lapse_notified_at)
