import logging
import sys
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.logging import RedactSensitiveDataFilter
from accounts.models import ParentLink, StudentProfile
from tutors.models import TutorProfile

User = get_user_model()


def response_bytes(response):
    return b"".join(response.streaming_content)


class ProfilePrivacyTests(TestCase):
    def setUp(self):
        self.media_root = TemporaryDirectory()
        self.private_root = TemporaryDirectory()
        self.addCleanup(self.media_root.cleanup)
        self.addCleanup(self.private_root.cleanup)
        override = override_settings(
            MEDIA_ROOT=self.media_root.name,
            PRIVATE_MEDIA_ROOT=self.private_root.name,
        )
        override.enable()
        self.addCleanup(override.disable)

    def make_user(self, email, role, **fields):
        return User.objects.create_user(
            email=email,
            role=role,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
            **fields,
        )

    def add_picture(self, user, content=b"private-picture"):
        user.picture.save("image.png", ContentFile(content), save=True)

    def picture_url(self, user):
        return reverse("accounts:profile_picture", args=(user.pk,))

    def read_picture(self, response):
        try:
            return response_bytes(response)
        finally:
            response.close()

    def test_student_picture_access_is_limited_to_student_current_parent_or_staff(self):
        student = self.make_user(
            "student@example.com",
            User.Role.STUDENT,
            first_name="Sam",
            last_name="Learner",
        )
        self.add_picture(student)
        parent = self.make_user(
            "parent@example.com",
            User.Role.PARENT,
            first_name="Pat",
            last_name="Parent",
        )
        link = ParentLink.objects.create(
            student=student,
            parent=parent,
            status=ParentLink.Status.APPROVED,
            decided_at=timezone.now(),
        )
        url = self.picture_url(student)

        self.client.force_login(student)
        self.assertEqual(self.read_picture(self.client.get(url)), b"private-picture")

        self.client.force_login(parent)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        response.close()

        link.status = ParentLink.Status.ENDED
        link.ended_at = timezone.now()
        link.save(update_fields=("status", "ended_at"))
        self.assertEqual(self.client.get(url).status_code, 404)

        stranger = self.make_user("stranger@example.com", User.Role.STUDENT)
        self.client.force_login(stranger)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 404)

        staff = User.objects.create_superuser(
            email="staff@example.com",
            password="Valid-password-123",
        )
        self.client.force_login(staff)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        response.close()

    def test_only_published_tutor_pictures_are_public(self):
        tutor = self.make_user(
            "tutor@example.com",
            User.Role.TUTOR,
            first_name="Taylor",
            last_name="Tutor",
        )
        profile = tutor.tutor_profile
        profile.is_published = True
        profile.save(update_fields=("is_published",))
        self.add_picture(tutor)

        self.assertEqual(
            self.read_picture(self.client.get(self.picture_url(tutor))),
            b"private-picture",
        )

        profile.is_hidden = True
        profile.save(update_fields=("is_hidden",))
        self.assertEqual(self.client.get(self.picture_url(tutor)).status_code, 404)

    def test_private_picture_view_can_read_existing_media_during_migration(self):
        student = self.make_user("legacy@example.com", User.Role.STUDENT)
        student.picture.name = "profile_pictures/legacy.png"
        student.save(update_fields=("picture",))
        old_file = Path(self.media_root.name) / student.picture.name
        old_file.parent.mkdir(parents=True)
        old_file.write_bytes(b"legacy-picture")
        self.client.force_login(student)

        response = self.client.get(self.picture_url(student))

        self.assertEqual(self.read_picture(response), b"legacy-picture")

    def test_picture_move_is_verified_and_idempotent(self):
        student = self.make_user("move@example.com", User.Role.STUDENT)
        student.picture.name = "profile_pictures/legacy.png"
        student.save(update_fields=("picture",))
        old_file = Path(self.media_root.name) / student.picture.name
        old_file.parent.mkdir(parents=True)
        old_file.write_bytes(b"legacy-picture")

        call_command("move_profile_pictures", verbosity=0)
        private_file = Path(self.private_root.name) / student.picture.name
        self.assertEqual(private_file.read_bytes(), b"legacy-picture")
        self.assertFalse(old_file.exists())

        call_command("move_profile_pictures", verbosity=0)
        self.assertEqual(private_file.read_bytes(), b"legacy-picture")

    def test_authenticated_pages_are_marked_no_store(self):
        student = self.make_user("cache@example.com", User.Role.STUDENT)
        self.client.force_login(student)

        response = self.client.get(reverse("accounts:profile"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response["Pragma"], "no-cache")

    def test_public_tutor_page_uses_public_name_and_does_not_expose_contact_data(self):
        tutor = self.make_user(
            "taylor.private@example.com",
            User.Role.TUTOR,
            first_name="Taylor",
            last_name="Tutor",
        )
        tutor.tutor_profile.is_published = True
        tutor.tutor_profile.save(update_fields=("is_published",))
        self.add_picture(tutor)

        response = self.client.get(
            reverse(
                "tutors:public_profile",
                args=(tutor.tutor_profile.public_id,),
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Taylor T.")
        self.assertNotContains(response, "taylor.private@example.com")
        self.assertContains(response, self.picture_url(tutor))


class PersonalDataLogTests(TestCase):
    def test_public_name_hides_minor_surname_and_missing_dob_is_minor(self):
        student = User.objects.create_user(
            email="minor@example.com",
            role=User.Role.STUDENT,
            first_name="Casey",
            last_name="Private",
        )
        self.assertEqual(student.public_name, "Casey")

        profile = StudentProfile.objects.get(user=student)
        profile.date_of_birth = date(1990, 1, 1)
        profile.save(update_fields=("date_of_birth",))
        student.refresh_from_db()
        self.assertEqual(student.public_name, "Casey P.")

    def test_logging_filter_redacts_email_and_token_routes(self):
        record = logging.LogRecord(
            "django.server",
            logging.INFO,
            __file__,
            1,
            "GET /accounts/verify/private-token/ child@example.com",
            (),
            None,
        )
        record.request = object()

        self.assertTrue(RedactSensitiveDataFilter().filter(record))
        self.assertNotIn("private-token", record.msg)
        self.assertNotIn("child@example.com", record.msg)
        self.assertIsNone(record.request)

    def test_logging_filter_redacts_sensitive_exception_details(self):
        try:
            raise ValueError(
                "invalid token /accounts/verify/secret-token/ for child@example.com"
            )
        except ValueError:
            record = logging.LogRecord(
                "django.request",
                logging.ERROR,
                __file__,
                1,
                "Request failed",
                (),
                sys.exc_info(),
            )

        RedactSensitiveDataFilter().filter(record)

        self.assertNotIn("secret-token", record.exc_text)
        self.assertNotIn("child@example.com", record.exc_text)
        self.assertIsNone(record.exc_info)


class DevelopmentLoggingConfigurationTests(TestCase):
    def test_runserver_request_logger_has_a_redacting_console_handler(self):
        server_logger = settings.LOGGING["loggers"]["django.server"]
        console_handler = settings.LOGGING["handlers"]["console"]

        self.assertIn("console", server_logger["handlers"])
        self.assertEqual(server_logger["level"], "INFO")
        self.assertIn("redact_sensitive_data", console_handler["filters"])

    def test_debug_console_email_backend_prints_the_verification_message(self):
        from django.core import mail

        with override_settings(
            EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend"
        ), patch("sys.stdout") as stdout:
            mail.send_mail(
                "Verify account",
                "https://example.test/accounts/verify/private-token/",
                "sender@example.com",
                ["child@example.com"],
            )
        output = "".join(
            str(call.args[0]) for call in stdout.write.call_args_list
        )
        self.assertIn("Verify account", output)
        self.assertIn("private-token", output)
        self.assertIn("child@example.com", output)
