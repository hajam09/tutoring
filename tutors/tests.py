import os
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from io import StringIO
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from accounts.data_protection import record_legal_acceptance
from community.models import Review

from .forms import (
    AvailabilityGridForm,
    EducationForm,
    SubjectOfferedForm,
    TutorProfileForm,
    TutorQualificationForm,
    availability_slot_field_name,
)
from .models import (
    MAX_CERTIFICATE_SIZE,
    AvailabilityPeriod,
    AvailabilitySlot,
    BadgeType,
    Education,
    Favourite,
    Subject,
    SubjectOffered,
    TeachingLevel,
    TeachingFeature,
    TutorProfile,
    TutorQualification,
    TutorBadge,
    TutorBadgeAudit,
)
from .services import get_public_badges, get_valid_badges, has_valid_badge

User = get_user_model()


class TutorProfileTests(TestCase):
    def setUp(self):
        self.tutor = User.objects.create_user(
            email="taylor.private@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            first_name="Taylor",
            last_name="Reed",
            email_verified_at=timezone.now(),
        )
        self.profile = self.tutor.tutor_profile
        self.client.force_login(self.tutor)

    def publish_data(self, **overrides):
        data = {
            "summary": "Patient tutor for confident learning",
            "about": "I make learning supportive and engaging.",
            "teaches_online": "on",
            "teaches_in_person": "",
            "town": "",
            "is_published": "on",
            "confirm_adult": "on",
        }
        data.update(overrides)
        return data

    def create_subject_offer(self, user=None, price="15.00"):
        user = user or self.tutor
        return SubjectOffered.objects.create(
            tutor=user.tutor_profile,
            subject=Subject.objects.get(name="Mathematics"),
            level=TeachingLevel.GCSE,
            price_per_hour=price,
        )

    def test_publishing_and_unpublishing_profile(self):
        self.create_subject_offer()
        response = self.client.post(
            reverse("tutors:edit_profile"),
            self.publish_data(),
        )
        self.assertRedirects(response, reverse("tutors:edit_profile"))
        self.profile.refresh_from_db()
        self.assertTrue(self.profile.is_published)
        self.assertIsNotNone(self.profile.confirmed_adult_at)
        self.assertEqual(self.profile.summary, "Patient tutor for confident learning")

        response = self.client.post(reverse("tutors:edit_profile"), {})
        self.assertRedirects(response, reverse("tutors:edit_profile"))
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.is_published)
        self.assertIsNotNone(self.profile.confirmed_adult_at)

    def test_publishing_requires_all_conditions_and_adult_confirmation(self):
        self.create_subject_offer()
        cases = (
            (self.publish_data(summary=""), "summary"),
            (self.publish_data(about=""), "about"),
            (
                self.publish_data(teaches_online="", teaches_in_person=""),
                "teaches_online",
            ),
            (
                self.publish_data(
                    teaches_online="",
                    teaches_in_person="on",
                    town="",
                ),
                "town",
            ),
            (self.publish_data(confirm_adult=""), "confirm_adult"),
        )
        for data, field_name in cases:
            with self.subTest(field=field_name):
                form = TutorProfileForm(
                    data,
                    instance=self.profile,
                    user=self.tutor,
                )
                self.assertFalse(form.is_valid())
                self.assertIn(field_name, form.errors)

        no_offer_tutor = User.objects.create_user(
            email="no-offer@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        no_offer_form = TutorProfileForm(
            self.publish_data(),
            instance=no_offer_tutor.tutor_profile,
            user=no_offer_tutor,
        )
        self.assertFalse(no_offer_form.is_valid())
        self.assertIn("is_published", no_offer_form.errors)

        unverified = User.objects.create_user(
            email="unverified@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        self.create_subject_offer(unverified)
        unverified_form = TutorProfileForm(
            self.publish_data(),
            instance=unverified.tutor_profile,
            user=unverified,
        )
        self.assertFalse(unverified_form.is_valid())
        self.assertIn("is_published", unverified_form.errors)

    def test_contact_details_and_links_are_rejected_in_summary_and_about(self):
        contact_details = (
            "email me at hello@example.com",
            "Call 07700 900000",
            "Visit https://example.com",
            "Visit example.com",
        )
        for field_name in ("summary", "about"):
            for value in contact_details:
                data = self.publish_data(is_published="")
                data[field_name] = value
                with self.subTest(field=field_name, value=value):
                    form = TutorProfileForm(
                        data,
                        instance=self.profile,
                        user=self.tutor,
                    )
                    self.assertFalse(form.is_valid())
                    self.assertIn(field_name, form.errors)

    def test_public_page_is_private_safe_escaped_and_shows_active_features(self):
        self.create_subject_offer()
        active_feature = TeachingFeature.objects.create(
            name="Patient explanations",
        )
        inactive_feature = TeachingFeature.objects.create(
            name="Internal note",
            active=False,
        )
        response = self.client.post(
            reverse("tutors:edit_profile"),
            self.publish_data(
                about="<script>alert('not safe')</script>",
                teaches_in_person="on",
                town="York",
            ),
        )
        self.assertEqual(response.status_code, 302)
        self.profile.refresh_from_db()
        self.profile.teaching_features.add(active_feature, inactive_feature)

        public_url = reverse(
            "tutors:public_profile",
            args=(self.profile.public_id,),
        )
        response = self.client.get(public_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Taylor")
        self.assertContains(response, "R.")
        self.assertNotContains(response, "Taylor Reed")
        self.assertContains(response, "Patient tutor for confident learning")
        self.assertContains(response, "&lt;script&gt;")
        self.assertNotContains(response, "<script>")
        self.assertContains(response, active_feature.name)
        self.assertNotContains(response, inactive_feature.name)
        self.assertContains(response, "Online")
        self.assertContains(response, "York")
        self.assertNotContains(response, self.tutor.email)
        self.assertContains(
            response,
            f"/bookings/request/{self.profile.public_id}/",
        )

    def test_public_page_returns_404_for_unpublished_inactive_or_unverified_tutors(self):
        public_url = reverse(
            "tutors:public_profile",
            args=(self.profile.public_id,),
        )
        self.assertEqual(self.client.get(public_url).status_code, 404)

        self.profile.is_published = True
        self.profile.confirmed_adult_at = self.profile.created_at
        self.profile.save(update_fields=("is_published", "confirmed_adult_at"))
        self.tutor.is_active = False
        self.tutor.save(update_fields=("is_active",))
        self.assertEqual(self.client.get(public_url).status_code, 404)

        self.tutor.is_active = True
        self.tutor.email_verified_at = None
        self.tutor.save(update_fields=("is_active", "email_verified_at"))
        self.assertEqual(self.client.get(public_url).status_code, 404)

        another_id = TutorProfile.objects.exclude(pk=self.profile.pk).first()
        unknown_public_id = (
            another_id.public_id if another_id else "00000000-0000-0000-0000-000000000001"
        )
        self.assertEqual(
            self.client.get(
                reverse("tutors:public_profile", args=(unknown_public_id,))
            ).status_code,
            404,
        )

    def test_only_tutors_edit_their_own_profile(self):
        original_summary = "My saved profile"
        self.profile.summary = original_summary
        self.profile.save(update_fields=("summary",))
        other_tutor = User.objects.create_user(
            email="other@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            email_verified_at=self.tutor.email_verified_at,
        )
        self.client.force_login(other_tutor)
        response = self.client.post(
            reverse("tutors:edit_profile"),
            self.publish_data(
                summary="A different tutor's description",
                is_published="",
                confirm_adult="",
            ),
        )

        self.assertRedirects(response, reverse("tutors:edit_profile"))
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.summary, original_summary)
        self.assertEqual(
            TutorProfile.objects.get(user=other_tutor).summary,
            "A different tutor's description",
        )

        student = User.objects.create_user(
            email="student@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
            email_verified_at=self.tutor.email_verified_at,
        )
        self.client.force_login(student)
        self.assertEqual(
            self.client.get(reverse("tutors:edit_profile")).status_code,
            403,
        )


class EducationTests(TestCase):
    def setUp(self):
        self.tutor = User.objects.create_user(
            email="education.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            first_name="Alex",
            last_name="Teacher",
            email_verified_at=timezone.now(),
        )
        self.profile = self.tutor.tutor_profile
        self.client.force_login(self.tutor)
        self.today = timezone.localdate()
        self.start_date = date(self.today.year - 3, 9, 1)

    def create_education(self, **overrides):
        values = {
            "tutor": self.profile,
            "school_name": "North University",
            "qualification": "Bachelor of Science",
            "start_date": self.start_date,
            "end_date": None,
        }
        values.update(overrides)
        return Education.objects.create(**values)

    def test_valid_date_ranges_and_date_validation(self):
        current_study = Education(
            tutor=self.profile,
            school_name="North University",
            qualification="Bachelor of Science",
            start_date=self.start_date,
        )
        current_study.full_clean()
        self.assertIsNone(current_study.end_date)

        expected_finish = Education(
            tutor=self.profile,
            school_name="North University",
            qualification="Master of Science",
            start_date=self.start_date,
            end_date=self.today + timedelta(days=365),
        )
        expected_finish.full_clean()

        before_start = Education(
            tutor=self.profile,
            school_name="North University",
            qualification="Bachelor of Science",
            start_date=self.today,
            end_date=self.today - timedelta(days=1),
        )
        with self.assertRaises(ValidationError) as error:
            before_start.full_clean()
        self.assertIn("end_date", error.exception.message_dict)

        future_start = Education(
            tutor=self.profile,
            school_name="North University",
            qualification="Future Degree",
            start_date=self.today + timedelta(days=1),
        )
        with self.assertRaises(ValidationError) as error:
            future_start.full_clean()
        self.assertIn("start_date", error.exception.message_dict)

    def test_database_constraint_rejects_end_before_start(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.create_education(
                    start_date=self.today,
                    end_date=self.today - timedelta(days=1),
                )

    def test_form_rejects_contact_details_in_school_and_qualification(self):
        for field_name in ("school_name", "qualification"):
            for value in (
                "contact@example.com",
                "https://example.com",
                "example.co.uk",
                "Call 07700 900000",
            ):
                data = {
                    "school_name": "North University",
                    "qualification": "Bachelor of Science",
                    "start_date": self.start_date.isoformat(),
                    "end_date": "",
                }
                data[field_name] = value
                with self.subTest(field=field_name, value=value):
                    form = EducationForm(data)
                    self.assertFalse(form.is_valid())
                    self.assertIn(field_name, form.errors)

    def test_tutor_can_add_edit_and_confirm_deletion(self):
        add_url = reverse("tutors:education_add")
        response = self.client.post(
            add_url,
            {
                "school_name": "West College",
                "qualification": "Diploma",
                "start_date": self.start_date.isoformat(),
                "end_date": "",
                "tutor": 999999,
            },
        )
        self.assertRedirects(response, reverse("tutors:edit_profile"))
        education = Education.objects.get(tutor=self.profile)
        self.assertEqual(education.school_name, "West College")
        self.assertEqual(education.qualification, "Diploma")

        edit_url = reverse(
            "tutors:education_edit",
            kwargs={"education_id": education.pk},
        )
        response = self.client.post(
            edit_url,
            {
                "school_name": "West College",
                "qualification": "Advanced Diploma",
                "start_date": self.start_date.isoformat(),
                "end_date": "",
                "tutor": 999999,
            },
        )
        self.assertRedirects(response, reverse("tutors:edit_profile"))
        education.refresh_from_db()
        self.assertEqual(education.qualification, "Advanced Diploma")
        self.assertEqual(education.tutor, self.profile)

        delete_url = reverse(
            "tutors:education_delete",
            kwargs={"education_id": education.pk},
        )
        self.assertEqual(self.client.get(delete_url).status_code, 200)
        self.assertEqual(self.client.post(delete_url).status_code, 200)
        self.assertTrue(Education.objects.filter(pk=education.pk).exists())
        response = self.client.post(delete_url, {"confirm_delete": "on"})
        self.assertRedirects(response, reverse("tutors:edit_profile"))
        self.assertFalse(Education.objects.filter(pk=education.pk).exists())

    def test_other_tutor_gets_404_and_students_or_parents_get_403(self):
        education = self.create_education()
        edit_url = reverse(
            "tutors:education_edit",
            kwargs={"education_id": education.pk},
        )
        delete_url = reverse(
            "tutors:education_delete",
            kwargs={"education_id": education.pk},
        )
        other_tutor = User.objects.create_user(
            email="another.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        self.client.force_login(other_tutor)
        self.assertEqual(self.client.get(edit_url).status_code, 404)
        self.assertEqual(self.client.get(delete_url).status_code, 404)

        for role in (User.Role.STUDENT, User.Role.PARENT):
            user = User.objects.create_user(
                email=f"{role.lower()}@example.com",
                role=role,
                password="Valid-password-123",
            )
            with self.subTest(role=role):
                self.client.force_login(user)
                self.assertEqual(
                    self.client.get(reverse("tutors:education_add")).status_code,
                    403,
                )
                self.assertEqual(self.client.get(edit_url).status_code, 403)
                self.assertEqual(self.client.get(delete_url).status_code, 403)

    def test_public_page_shows_newest_education_first_and_current_study(self):
        older = self.create_education(
            school_name="Older University",
            qualification="Earlier Degree",
            start_date=date(self.today.year - 12, 9, 1),
            end_date=date(self.today.year - 8, 6, 1),
        )
        current = self.create_education(
            school_name="Current University",
            qualification="Current Degree",
            start_date=date(self.today.year - 2, 9, 1),
        )
        self.profile.is_published = True
        self.profile.save(update_fields=("is_published",))

        response = self.client.get(
            reverse("tutors:public_profile", args=(self.profile.public_id,))
        )

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertLess(
            content.index(current.school_name),
            content.index(older.school_name),
        )
        self.assertIn(f"{current.start_date.year}&ndash;", content)
        self.assertIn("Present", content)
        self.assertIn(f"{older.start_date.year}&ndash;", content)
        self.assertIn(str(older.end_date.year), content)

        self.profile.is_published = False
        self.profile.save(update_fields=("is_published",))
        self.assertEqual(
            self.client.get(
                reverse("tutors:public_profile", args=(self.profile.public_id,))
            ).status_code,
            404,
        )


class TutorQualificationTests(TestCase):
    pdf_content = b"%PDF-1.7\nPrivate qualification certificate"

    def setUp(self):
        self.temporary_directory = TemporaryDirectory()
        self.private_root = os.path.join(self.temporary_directory.name, "private")
        self.media_root = os.path.join(self.temporary_directory.name, "media")
        self.settings_override = override_settings(
            PRIVATE_MEDIA_ROOT=self.private_root,
            MEDIA_ROOT=self.media_root,
        )
        self.settings_override.enable()
        self.tutor = User.objects.create_user(
            email="qualification.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            first_name="Sam",
            last_name="Teacher",
            email_verified_at=timezone.now(),
        )
        self.profile = self.tutor.tutor_profile
        self.subject = Subject.objects.create(name="Qualification Test Subject")
        self.client.force_login(self.tutor)

    def tearDown(self):
        self.settings_override.disable()
        self.temporary_directory.cleanup()

    def uploaded_pdf(self, name="certificate.pdf", content=None):
        return SimpleUploadedFile(
            name,
            content if content is not None else self.pdf_content,
            content_type="application/pdf",
        )

    def qualification_data(self, **overrides):
        data = {
            "subject": self.subject.pk,
            "level": TutorQualification.Level.BACHELOR_DEGREE,
            "grade": "First",
        }
        data.update(overrides)
        return data

    def test_subjects_seeded_and_names_are_unique_ignoring_case(self):
        self.assertTrue(Subject.objects.filter(name="Mathematics").exists())
        self.assertTrue(Subject.objects.filter(name="English").exists())
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Subject.objects.create(name="qualification test subject")

    def test_tutor_can_add_edit_and_delete_with_private_certificate_cleanup(self):
        add_url = reverse("tutors:qualification_add")
        response = self.client.post(
            add_url,
            self.qualification_data(certificate=self.uploaded_pdf()),
        )
        self.assertRedirects(response, reverse("tutors:edit_profile"))
        qualification = TutorQualification.objects.get(tutor=self.profile)
        old_name = qualification.certificate.name
        old_path = qualification.certificate.path

        self.assertRegex(
            old_name,
            r"^tutor_certificates/[0-9a-f]{32}\.pdf$",
        )
        self.assertTrue(os.path.isfile(old_path))
        with self.assertRaises(ValueError):
            qualification.certificate.url
        self.assertNotEqual(
            os.path.commonpath((old_path, self.media_root)),
            self.media_root,
        )

        edit_url = reverse(
            "tutors:qualification_edit",
            kwargs={"qualification_id": qualification.pk},
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                edit_url,
                self.qualification_data(
                    level=TutorQualification.Level.MASTER_DEGREE,
                    grade="Distinction",
                    certificate=self.uploaded_pdf("replacement.pdf"),
                    tutor=999999,
                ),
            )
        self.assertRedirects(response, reverse("tutors:edit_profile"))
        qualification.refresh_from_db()
        self.assertEqual(qualification.tutor, self.profile)
        self.assertEqual(qualification.level, TutorQualification.Level.MASTER_DEGREE)
        self.assertEqual(qualification.grade, "Distinction")
        self.assertFalse(os.path.exists(old_path))
        new_path = qualification.certificate.path
        self.assertTrue(os.path.isfile(new_path))

        delete_url = reverse(
            "tutors:qualification_delete",
            kwargs={"qualification_id": qualification.pk},
        )
        self.assertEqual(self.client.get(delete_url).status_code, 200)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(delete_url, {"confirm_delete": "on"})
        self.assertRedirects(response, reverse("tutors:edit_profile"))
        self.assertFalse(
            TutorQualification.objects.filter(pk=qualification.pk).exists()
        )
        self.assertFalse(os.path.exists(new_path))

    def test_certificate_validation_checks_content_and_size(self):
        cases = (
            (
                "wrong type",
                SimpleUploadedFile("certificate.txt", b"plain text"),
            ),
            (
                "renamed text file",
                SimpleUploadedFile("certificate.pdf", b"not a PDF"),
            ),
            (
                "oversized",
                self.uploaded_pdf(
                    content=b"%PDF-1.7\n" + b"x" * MAX_CERTIFICATE_SIZE,
                ),
            ),
        )
        for label, uploaded_file in cases:
            with self.subTest(case=label):
                response = self.client.post(
                    reverse("tutors:qualification_add"),
                    self.qualification_data(certificate=uploaded_file),
                )
                self.assertEqual(response.status_code, 200)
                self.assertIn("certificate", response.context["form"].errors)
        self.assertFalse(
            TutorQualification.objects.filter(tutor=self.profile).exists()
        )

    def test_image_certificates_are_detected_from_contents_not_filename(self):
        for image_format, extension, filename in (
            ("PNG", "png", "certificate.pdf"),
            ("JPEG", "jpg", "certificate.txt"),
        ):
            output = BytesIO()
            Image.new("RGB", (2, 2), color="blue").save(
                output,
                format=image_format,
            )
            response = self.client.post(
                reverse("tutors:qualification_add"),
                self.qualification_data(
                    certificate=SimpleUploadedFile(
                        filename,
                        output.getvalue(),
                    )
                ),
            )
            with self.subTest(format=image_format):
                self.assertRedirects(response, reverse("tutors:edit_profile"))
                qualification = TutorQualification.objects.latest("pk")
                self.assertTrue(
                    qualification.certificate.name.endswith(f".{extension}")
                )

    def test_nonowners_are_refused_and_public_pages_hide_certificate(self):
        response = self.client.post(
            reverse("tutors:qualification_add"),
            self.qualification_data(certificate=self.uploaded_pdf()),
        )
        self.assertRedirects(response, reverse("tutors:edit_profile"))
        qualification = TutorQualification.objects.get(tutor=self.profile)
        other_tutor = User.objects.create_user(
            email="another.qualification.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        edit_url = reverse(
            "tutors:qualification_edit",
            kwargs={"qualification_id": qualification.pk},
        )
        delete_url = reverse(
            "tutors:qualification_delete",
            kwargs={"qualification_id": qualification.pk},
        )
        self.client.force_login(other_tutor)
        self.assertEqual(self.client.get(edit_url).status_code, 404)
        self.assertEqual(self.client.get(delete_url).status_code, 404)

        for role in (User.Role.STUDENT, User.Role.PARENT):
            user = User.objects.create_user(
                email=f"{role.lower()}-qualification@example.com",
                role=role,
                password="Valid-password-123",
            )
            with self.subTest(role=role):
                self.client.force_login(user)
                self.assertEqual(
                    self.client.get(reverse("tutors:qualification_add")).status_code,
                    403,
                )
                self.assertEqual(self.client.get(edit_url).status_code, 403)
                self.assertEqual(self.client.get(delete_url).status_code, 403)

        self.profile.is_published = True
        self.profile.save(update_fields=("is_published",))
        self.client.force_login(self.tutor)
        response = self.client.get(
            reverse("tutors:public_profile", args=(self.profile.public_id,))
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.subject.name)
        self.assertContains(response, "Bachelor")
        self.assertNotContains(response, "certificate")
        self.assertNotContains(response, "verified")

        response = self.client.get(reverse("tutors:edit_profile"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.subject.name)
        self.assertContains(response, "Bachelor")
        self.assertNotContains(response, "certificate")
        self.assertNotContains(response, "attached")

    def test_certificate_download_requires_staff_view_permission(self):
        response = self.client.post(
            reverse("tutors:qualification_add"),
            self.qualification_data(
                certificate=self.uploaded_pdf("client-name.pdf"),
            ),
        )
        self.assertRedirects(response, reverse("tutors:edit_profile"))
        qualification = TutorQualification.objects.get(tutor=self.profile)
        download_url = reverse(
            "tutors:qualification_certificate",
            kwargs={"qualification_id": qualification.pk},
        )

        self.client.logout()
        self.assertEqual(self.client.get(download_url).status_code, 302)
        self.client.force_login(self.tutor)
        self.assertEqual(self.client.get(download_url).status_code, 403)

        staff_without_permission = User.objects.create_user(
            email="staff-no-permission@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            is_staff=True,
        )
        self.client.force_login(staff_without_permission)
        self.assertEqual(self.client.get(download_url).status_code, 403)

        staff_with_permission = User.objects.create_user(
            email="staff-with-permission@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            is_staff=True,
        )
        permission = Permission.objects.get(
            content_type__app_label="tutors",
            codename="view_tutorqualification",
        )
        nonstaff_with_permission = User.objects.create_user(
            email="nonstaff-with-permission@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        nonstaff_with_permission.user_permissions.add(permission)
        self.client.force_login(nonstaff_with_permission)
        self.assertEqual(self.client.get(download_url).status_code, 403)

        staff_with_permission.user_permissions.add(permission)
        self.client.force_login(staff_with_permission)
        response = self.client.get(download_url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        try:
            self.assertEqual(
                b"".join(response.streaming_content),
                self.pdf_content,
            )
        finally:
            response.close()

        admin = User.objects.create_superuser(
            email="qualification-admin@example.com",
            password="Valid-password-123",
        )
        self.client.force_login(admin)
        response = self.client.get(download_url)
        self.assertEqual(response.status_code, 200)
        response.close()


class TutorBadgeTests(TestCase):
    pdf_content = b"%PDF-1.7\nPrivate badge evidence"

    def setUp(self):
        self.temporary_directory = TemporaryDirectory()
        self.private_root = os.path.join(self.temporary_directory.name, "private")
        self.media_root = os.path.join(self.temporary_directory.name, "media")
        self.settings_override = override_settings(
            PRIVATE_MEDIA_ROOT=self.private_root,
            MEDIA_ROOT=self.media_root,
        )
        self.settings_override.enable()
        self.tutor = User.objects.create_user(
            email="badge.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        self.profile = self.tutor.tutor_profile
        self.badge_type = BadgeType.objects.create(
            code="BADGE_TEST",
            name="Test badge",
            description="A badge for tests.",
            evidence_guidance="Upload evidence.",
        )
        self.client.force_login(self.tutor)

    def tearDown(self):
        self.settings_override.disable()
        self.temporary_directory.cleanup()

    def uploaded_pdf(self, name="evidence.pdf", content=None):
        return SimpleUploadedFile(
            name,
            content if content is not None else self.pdf_content,
            content_type="application/pdf",
        )

    def test_badge_types_are_seeded(self):
        self.assertTrue(
            {
                "IDENTITY",
                "ENHANCED_DBS",
                "SC_CLEARANCE",
                "QUALIFICATION",
                "TRUSTED_BY_SCHOOL",
            }.issubset(set(BadgeType.objects.values_list("code", flat=True)))
        )

    def test_my_badges_explains_application_status_and_next_steps(self):
        pending = TutorBadge.objects.create(
            tutor=self.profile,
            badge_type=self.badge_type,
        )
        approved_type = BadgeType.objects.create(
            code="APPROVED_TEST",
            name="Approved badge",
            description="A reviewed credential.",
            evidence_guidance="Provide a certificate.",
        )
        TutorBadge.objects.create(
            tutor=self.profile,
            badge_type=approved_type,
            status=TutorBadge.Status.APPROVED,
            reviewed_at=timezone.now(),
        )
        rejected_type = BadgeType.objects.create(
            code="REJECTED_TEST",
            name="Rejected badge",
            description="A credential requiring review.",
            evidence_guidance="Provide valid evidence.",
        )
        TutorBadge.objects.create(
            tutor=self.profile,
            badge_type=rejected_type,
            status=TutorBadge.Status.REJECTED,
            rejection_reason="The document was not readable.",
        )
        closed_type = BadgeType.objects.create(
            code="CLOSED_TEST",
            name="Closed badge",
            description="Not currently accepting applications.",
            evidence_guidance="No evidence guidance.",
            active=False,
        )

        response = self.client.get(reverse("tutors:my_badges"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="card badge-application-card h-100"')
        self.assertContains(response, "Your application is being reviewed.")
        self.assertContains(response, "Withdraw application")
        self.assertContains(
            response,
            reverse("tutors:badge_application_withdraw", args=(pending.pk,)),
        )
        self.assertContains(response, "Apply again")
        self.assertContains(response, "The document was not readable.")
        self.assertContains(response, "Applications for this badge are currently closed.")

    def test_apply_and_withdraw_pending_application_deletes_evidence(self):
        response = self.client.post(
            reverse(
                "tutors:badge_application_add",
                kwargs={"badge_type_id": self.badge_type.pk},
            ),
            {
                "evidence": self.uploaded_pdf(),
                "tutor_note": "Sensitive tutor note",
                "status": TutorBadge.Status.APPROVED,
                "tutor": 999999,
                "reviewed_by": self.tutor.pk,
                "reviewed_at": timezone.now().isoformat(),
                "expires_on": "2030-01-01",
                "rejection_reason": "Tampered",
            },
        )
        self.assertRedirects(response, reverse("tutors:my_badges"))
        application = TutorBadge.objects.get(tutor=self.profile)
        self.assertEqual(application.status, TutorBadge.Status.PENDING)
        self.assertEqual(application.tutor, self.profile)
        self.assertIsNone(application.reviewed_by)
        self.assertIsNone(application.reviewed_at)
        self.assertIsNone(application.expires_on)
        self.assertEqual(application.rejection_reason, "")
        self.assertEqual(application.tutor_note, "Sensitive tutor note")
        self.assertTrue(
            TutorBadgeAudit.objects.filter(
                application_id=application.pk,
                new_status=TutorBadge.Status.PENDING,
            ).exists()
        )
        evidence_name = application.evidence.name
        evidence_path = application.evidence.path
        self.assertRegex(
            evidence_name,
            r"^tutor_badge_evidence/[0-9a-f]{32}\.pdf$",
        )
        self.assertTrue(os.path.isfile(evidence_path))
        self.assertNotEqual(
            os.path.commonpath((evidence_path, self.media_root)),
            self.media_root,
        )
        with self.assertRaises(ValueError):
            application.evidence.url

        withdraw_url = reverse(
            "tutors:badge_application_withdraw",
            kwargs={"badge_id": application.pk},
        )
        self.assertEqual(self.client.get(withdraw_url).status_code, 200)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                withdraw_url,
                {"confirm_withdraw": "on"},
            )
        self.assertRedirects(response, reverse("tutors:my_badges"))
        self.assertFalse(TutorBadge.objects.filter(pk=application.pk).exists())
        self.assertFalse(os.path.exists(evidence_path))
        withdrawal_audit = TutorBadgeAudit.objects.get(
            application_id=application.pk,
            new_status="WITHDRAWN",
        )
        self.assertIsNone(withdrawal_audit.tutor_badge)
        self.assertEqual(withdrawal_audit.changed_by, self.tutor)

    def test_note_only_badges_require_a_confirming_contact_note(self):
        badge_type = BadgeType.objects.get(code="SC_CLEARANCE")
        url = reverse(
            "tutors:badge_application_add",
            kwargs={"badge_type_id": badge_type.pk},
        )
        response = self.client.post(url, {"tutor_note": ""})
        self.assertEqual(response.status_code, 200)
        self.assertIn("tutor_note", response.context["form"].errors)

        response = self.client.post(
            url,
            {"tutor_note": "Alex Smith at Example School can confirm it."},
        )
        self.assertRedirects(response, reverse("tutors:my_badges"))
        application = TutorBadge.objects.get(tutor=self.profile, badge_type=badge_type)
        self.assertFalse(application.evidence)

    def test_only_one_pending_application_per_tutor_and_type(self):
        TutorBadge.objects.create(tutor=self.profile, badge_type=self.badge_type)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                TutorBadge.objects.create(
                    tutor=self.profile,
                    badge_type=self.badge_type,
                )

        response = self.client.post(
            reverse(
                "tutors:badge_application_add",
                kwargs={"badge_type_id": self.badge_type.pk},
            ),
            {"evidence": self.uploaded_pdf()},
        )
        self.assertRedirects(response, reverse("tutors:my_badges"))
        self.assertEqual(TutorBadge.objects.filter(tutor=self.profile).count(), 1)

    def test_bad_evidence_types_and_oversized_file_are_rejected(self):
        url = reverse(
            "tutors:badge_application_add",
            kwargs={"badge_type_id": self.badge_type.pk},
        )
        response = self.client.post(url, {})
        self.assertEqual(response.status_code, 200)
        self.assertIn("evidence", response.context["form"].errors)
        files = (
            SimpleUploadedFile("evidence.txt", b"plain text"),
            SimpleUploadedFile("renamed.pdf", b"not a PDF"),
            self.uploaded_pdf(
                content=b"%PDF-1.7\n" + b"x" * MAX_CERTIFICATE_SIZE,
            ),
        )
        for uploaded_file in files:
            with self.subTest(name=uploaded_file.name):
                response = self.client.post(url, {"evidence": uploaded_file})
                self.assertEqual(response.status_code, 200)
                self.assertIn("evidence", response.context["form"].errors)
        self.assertFalse(TutorBadge.objects.filter(tutor=self.profile).exists())

    def test_badge_pages_are_tutor_only_and_applications_are_owner_scoped(self):
        application = TutorBadge.objects.create(
            tutor=self.profile,
            badge_type=self.badge_type,
        )
        withdraw_url = reverse(
            "tutors:badge_application_withdraw",
            kwargs={"badge_id": application.pk},
        )
        other_tutor = User.objects.create_user(
            email="other.badge.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        self.client.force_login(other_tutor)
        self.assertEqual(self.client.get(withdraw_url).status_code, 404)

        for role in (User.Role.STUDENT, User.Role.PARENT):
            user = User.objects.create_user(
                email=f"{role.lower()}-badge@example.com",
                role=role,
                password="Valid-password-123",
            )
            self.client.force_login(user)
            self.assertEqual(
                self.client.get(reverse("tutors:my_badges")).status_code,
                403,
            )
            self.assertEqual(self.client.get(withdraw_url).status_code, 403)

    def test_evidence_download_requires_staff_and_permission(self):
        application = TutorBadge.objects.create(
            tutor=self.profile,
            badge_type=self.badge_type,
            evidence=self.uploaded_pdf(),
        )
        download_url = reverse(
            "tutors:badge_evidence",
            kwargs={"badge_id": application.pk},
        )
        self.client.logout()
        self.assertEqual(self.client.get(download_url).status_code, 302)
        self.client.force_login(self.tutor)
        self.assertEqual(self.client.get(download_url).status_code, 403)
        other_tutor = User.objects.create_user(
            email="badge-download-other-tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        self.client.force_login(other_tutor)
        self.assertEqual(self.client.get(download_url).status_code, 403)

        staff_without_permission = User.objects.create_user(
            email="badge-staff-no-permission@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            is_staff=True,
        )
        self.client.force_login(staff_without_permission)
        self.assertEqual(self.client.get(download_url).status_code, 403)

        for role in (User.Role.STUDENT, User.Role.PARENT):
            user = User.objects.create_user(
                email=f"{role.lower()}-badge-download@example.com",
                role=role,
                password="Valid-password-123",
            )
            self.client.force_login(user)
            self.assertEqual(self.client.get(download_url).status_code, 403)

        permission = Permission.objects.get(
            content_type__app_label="tutors",
            codename="view_tutorbadge",
        )
        nonstaff_with_permission = User.objects.create_user(
            email="badge-nonstaff-with-permission@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        nonstaff_with_permission.user_permissions.add(permission)
        self.client.force_login(nonstaff_with_permission)
        self.assertEqual(self.client.get(download_url).status_code, 403)

        staff_with_permission = User.objects.create_user(
            email="badge-staff-with-permission@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            is_staff=True,
        )
        staff_with_permission.user_permissions.add(permission)
        self.client.force_login(staff_with_permission)
        response = self.client.get(download_url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        try:
            self.assertEqual(
                b"".join(response.streaming_content),
                self.pdf_content,
            )
        finally:
            response.close()


class TutorBadgeReviewTests(TestCase):
    pdf_content = b"%PDF-1.7\nPrivate review evidence"

    def setUp(self):
        self.temporary_directory = TemporaryDirectory()
        self.private_root = os.path.join(self.temporary_directory.name, "private")
        self.settings_override = override_settings(
            PRIVATE_MEDIA_ROOT=self.private_root,
        )
        self.settings_override.enable()
        self.applicant = User.objects.create_user(
            email="review-applicant@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        self.profile = self.applicant.tutor_profile
        self.identity_type = BadgeType.objects.get(code="IDENTITY")
        self.enhanced_dbs_type = BadgeType.objects.get(code="ENHANCED_DBS")
        self.sc_clearance_type = BadgeType.objects.get(code="SC_CLEARANCE")
        self.reviewer = self.create_reviewer("badge-reviewer@example.com")
        self.client.force_login(self.reviewer)

    def tearDown(self):
        self.settings_override.disable()
        self.temporary_directory.cleanup()

    def create_reviewer(self, email):
        reviewer = User.objects.create_user(
            email=email,
            role=User.Role.TUTOR,
            password="Valid-password-123",
            is_staff=True,
        )
        permission = Permission.objects.get(
            content_type__app_label="tutors",
            codename="review_badges",
        )
        reviewer.user_permissions.add(permission)
        return reviewer

    def make_application(
        self,
        badge_type=None,
        tutor=None,
        status=TutorBadge.Status.PENDING,
        evidence=None,
        **overrides,
    ):
        return TutorBadge.objects.create(
            tutor=tutor or self.profile,
            badge_type=badge_type or self.identity_type,
            status=status,
            evidence=evidence,
            **overrides,
        )

    def uploaded_pdf(self):
        return SimpleUploadedFile(
            "evidence.pdf",
            self.pdf_content,
            content_type="application/pdf",
        )

    def action_url(self, action, application):
        return reverse(
            f"admin:tutors_tutorbadge_{action}",
            args=(application.pk,),
        )

    def test_queue_requires_review_permission_and_sorts_pending_oldest_first(self):
        first_tutor = User.objects.create_user(
            email="first-review-queue@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        second_tutor = User.objects.create_user(
            email="second-review-queue@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        older = self.make_application(tutor=first_tutor.tutor_profile)
        newer = self.make_application(tutor=second_tutor.tutor_profile)
        TutorBadge.objects.filter(pk=older.pk).update(
            created_at=timezone.now() - timedelta(days=2),
        )

        no_permission = User.objects.create_user(
            email="badge-review-no-permission@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            is_staff=True,
        )
        self.client.force_login(no_permission)
        queue_url = reverse("admin:tutors_tutorbadge_changelist")
        self.assertEqual(self.client.get(queue_url).status_code, 403)
        self.assertEqual(
            self.client.get(self.action_url("approve", older)).status_code,
            403,
        )

        self.client.force_login(self.reviewer)
        response = self.client.get(queue_url)
        self.assertEqual(response.status_code, 200)
        result_ids = [badge.pk for badge in response.context["cl"].result_list]
        self.assertLess(result_ids.index(older.pk), result_ids.index(newer.pk))
        self.assertIsNone(response.context["cl"].model_admin.actions)

    def test_staff_cannot_review_their_own_application(self):
        own_application = self.make_application(tutor=self.reviewer.tutor_profile)
        self.assertEqual(
            self.client.get(self.action_url("approve", own_application)).status_code,
            403,
        )

    def test_approval_and_rejection_are_single_item_decisions_with_audit(self):
        application = self.make_application(evidence=self.uploaded_pdf())
        evidence_path = application.evidence.path
        approve_url = self.action_url("approve", application)
        self.assertEqual(self.client.get(approve_url).status_code, 200)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(approve_url, {"confirm": "on"})
        self.assertRedirects(
            response,
            reverse("admin:tutors_tutorbadge_changelist"),
        )
        application.refresh_from_db()
        self.assertEqual(application.status, TutorBadge.Status.APPROVED)
        self.assertEqual(application.reviewed_by, self.reviewer)
        self.assertIsNotNone(application.reviewed_at)
        self.assertFalse(application.evidence)
        self.assertFalse(os.path.exists(evidence_path))
        approval_audit = TutorBadgeAudit.objects.get(
            tutor_badge=application,
            new_status=TutorBadge.Status.APPROVED,
        )
        self.assertEqual(approval_audit.changed_by, self.reviewer)

        self.assertEqual(
            self.client.get(self.action_url("reject", application)).status_code,
            409,
        )
        self.assertEqual(
            self.client.get(self.action_url("expire", application)).status_code,
            200,
        )

        pending = self.make_application()
        reject_url = self.action_url("reject", pending)
        response = self.client.post(reject_url, {"confirm": "on"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("reason", response.context["form"].errors)
        self.assertEqual(
            TutorBadge.objects.get(pk=pending.pk).status,
            TutorBadge.Status.PENDING,
        )
        response = self.client.post(
            reject_url,
            {"confirm": "on", "reason": "Evidence could not be verified."},
        )
        self.assertRedirects(
            response,
            reverse("admin:tutors_tutorbadge_changelist"),
        )
        pending.refresh_from_db()
        self.assertEqual(pending.status, TutorBadge.Status.REJECTED)
        self.assertEqual(
            pending.rejection_reason,
            "Evidence could not be verified.",
        )
        self.assertTrue(
            TutorBadgeAudit.objects.filter(
                tutor_badge=pending,
                previous_status=TutorBadge.Status.PENDING,
                new_status=TutorBadge.Status.REJECTED,
            ).exists()
        )
        self.client.force_login(self.applicant)
        badges_response = self.client.get(reverse("tutors:my_badges"))
        self.assertContains(badges_response, "Evidence could not be verified.")
        self.assertContains(
            badges_response,
            reverse(
                "tutors:badge_application_add",
                kwargs={"badge_type_id": pending.badge_type_id},
            ),
        )

    def test_approved_badge_can_be_revoked_with_reason_but_pending_cannot_expire(self):
        pending = self.make_application()
        self.assertEqual(self.client.get(self.action_url("expire", pending)).status_code, 409)

        application = self.make_application(
            status=TutorBadge.Status.APPROVED,
            expires_on=timezone.localdate() + timedelta(days=20),
            evidence=self.uploaded_pdf(),
        )
        evidence_path = application.evidence.path
        expire_url = self.action_url("expire", application)
        response = self.client.post(expire_url, {"confirm": "on"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("reason", response.context["form"].errors)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                expire_url,
                {"confirm": "on", "reason": "Tutor requested revocation."},
            )
        self.assertRedirects(
            response,
            reverse("admin:tutors_tutorbadge_changelist"),
        )
        application.refresh_from_db()
        self.assertEqual(application.status, TutorBadge.Status.EXPIRED)
        self.assertFalse(application.evidence)
        self.assertFalse(os.path.exists(evidence_path))
        audit = TutorBadgeAudit.objects.get(
            tutor_badge=application,
            new_status=TutorBadge.Status.EXPIRED,
        )
        self.assertEqual(audit.reason, "Tutor requested revocation.")

    def test_enhanced_dbs_approval_requires_identity_checklist_dates_and_expiry(self):
        application = self.make_application(
            badge_type=self.enhanced_dbs_type,
            evidence=self.uploaded_pdf(),
        )
        approve_url = self.action_url("approve", application)
        response = self.client.post(approve_url, {"confirm": "on"})
        self.assertEqual(response.status_code, 200)
        for field in (
            "expires_on",
            "certificate_issued_on",
            "certificate_original_seen",
            "certificate_name_matches_identity",
            "children_barred_list_included",
        ):
            self.assertIn(field, response.context["form"].errors)

        review_data = {
            "confirm": "on",
            "expires_on": (timezone.localdate() + timedelta(days=30)).isoformat(),
            "certificate_issued_on": date(2026, 1, 15).isoformat(),
            "certificate_original_seen": "on",
            "certificate_name_matches_identity": "on",
            "children_barred_list_included": "on",
        }
        response = self.client.post(approve_url, review_data)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "approved, current Identity badge is required")

        self.make_application(
            badge_type=self.identity_type,
            status=TutorBadge.Status.APPROVED,
        )
        response = self.client.post(approve_url, review_data)
        self.assertRedirects(
            response,
            reverse("admin:tutors_tutorbadge_changelist"),
        )
        application.refresh_from_db()
        self.assertEqual(application.status, TutorBadge.Status.APPROVED)
        self.assertEqual(application.expires_on, date.fromisoformat(review_data["expires_on"]))
        self.assertEqual(application.certificate_issued_on, date(2026, 1, 15))
        self.assertTrue(application.certificate_original_seen)
        self.assertTrue(application.certificate_name_matches_identity)
        self.assertTrue(application.children_barred_list_included)
        audit = TutorBadgeAudit.objects.get(
            tutor_badge=application,
            new_status=TutorBadge.Status.APPROVED,
        )
        self.assertTrue(audit.details["children_barred_list_included"])

    def test_recheck_dates_are_required_and_must_be_future(self):
        application = self.make_application(badge_type=self.sc_clearance_type)
        response = self.client.post(
            self.action_url("approve", application),
            {"confirm": "on", "expires_on": timezone.localdate().isoformat()},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("expires_on", response.context["form"].errors)
        self.assertEqual(
            TutorBadge.objects.get(pk=application.pk).status,
            TutorBadge.Status.PENDING,
        )

    def test_has_valid_badge_checks_current_expiry_at_call_time(self):
        application = self.make_application(
            status=TutorBadge.Status.APPROVED,
            expires_on=timezone.localdate() - timedelta(days=1),
        )
        self.assertFalse(has_valid_badge(self.profile, "IDENTITY"))
        application.expires_on = timezone.localdate()
        application.save(update_fields=("expires_on",))
        self.assertTrue(has_valid_badge(self.profile, "IDENTITY"))
        application.expires_on = timezone.localdate() + timedelta(days=1)
        application.save(update_fields=("expires_on",))
        self.assertTrue(has_valid_badge(self.profile, "IDENTITY"))

    def test_expiry_command_is_idempotent_and_records_audit(self):
        application = self.make_application(
            status=TutorBadge.Status.APPROVED,
            expires_on=timezone.localdate() - timedelta(days=1),
            evidence=self.uploaded_pdf(),
        )
        evidence_path = application.evidence.path
        first_output = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("expire_tutor_badges", stdout=first_output)
        application.refresh_from_db()
        self.assertEqual(application.status, TutorBadge.Status.EXPIRED)
        self.assertFalse(application.evidence)
        self.assertFalse(os.path.exists(evidence_path))
        self.assertIn("Expired 1", first_output.getvalue())

        second_output = StringIO()
        call_command("expire_tutor_badges", stdout=second_output)
        self.assertIn("Expired 0", second_output.getvalue())
        self.assertEqual(
            TutorBadgeAudit.objects.filter(
                tutor_badge=application,
                new_status=TutorBadge.Status.EXPIRED,
            ).count(),
            1,
        )


class PublicTutorBadgeTests(TestCase):
    def setUp(self):
        self.tutor = User.objects.create_user(
            email="public-badges.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        self.profile = self.tutor.tutor_profile
        self.profile.is_published = True
        self.profile.save(update_fields=("is_published",))
        self.client.force_login(self.tutor)
        self.badge_types = {
            badge_type.code: badge_type
            for badge_type in BadgeType.objects.filter(
                code__in=(
                    "IDENTITY",
                    "ENHANCED_DBS",
                    "SC_CLEARANCE",
                    "QUALIFICATION",
                    "TRUSTED_BY_SCHOOL",
                )
            )
        }

    def make_badge(self, code, status=TutorBadge.Status.APPROVED, **overrides):
        values = {
            "tutor": self.profile,
            "badge_type": self.badge_types[code],
            "status": status,
            "reviewed_at": timezone.now(),
        }
        values.update(overrides)
        return TutorBadge.objects.create(**values)

    def public_url(self):
        return reverse("tutors:public_profile", args=(self.profile.public_id,))

    def test_public_profile_uses_responsive_layout_and_prioritises_booking(self):
        SubjectOffered.objects.create(
            tutor=self.profile,
            subject=Subject.objects.get(name="Mathematics"),
            level=TeachingLevel.GCSE,
            price_per_hour="18.00",
        )
        response = self.client.get(self.public_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="surface-panel tutor-profile-hero mb-4"')
        self.assertContains(response, 'class="col-12 col-lg-8"')
        self.assertContains(response, 'class="col-12 col-lg-4"')
        self.assertContains(response, "Request a lesson")
        self.assertContains(response, "From £18.00 per hour")
        self.assertContains(response, "Weekly availability")
        self.assertContains(response, 'aria-label="Tutor details"')
        self.assertContains(response, 'alt=""')

    def test_only_active_approved_unexpired_badges_are_valid(self):
        for status in TutorBadge.Status.values:
            with self.subTest(status=status):
                badge_type = BadgeType.objects.create(
                    code=f"STATUS_{status}",
                    name=f"{status.title()} status test",
                    description="Test",
                    evidence_guidance="Test",
                )
                badge = TutorBadge.objects.create(
                    tutor=self.profile,
                    badge_type=badge_type,
                    status=status,
                    reviewed_at=timezone.now(),
                )
                valid_badges = get_valid_badges(self.profile)
                self.assertEqual(
                    badge in valid_badges,
                    status == TutorBadge.Status.APPROVED,
                )
                badge.delete()

        identity = self.make_badge("IDENTITY")
        today = timezone.localdate()
        identity.expires_on = today - timedelta(days=1)
        identity.save(update_fields=("expires_on",))
        self.assertFalse(has_valid_badge(self.profile, "IDENTITY"))
        identity.expires_on = today
        identity.save(update_fields=("expires_on",))
        self.assertTrue(has_valid_badge(self.profile, "IDENTITY"))
        self.assertTrue(has_valid_badge(self.tutor, "IDENTITY"))
        identity.expires_on = today + timedelta(days=1)
        identity.save(update_fields=("expires_on",))
        self.assertTrue(has_valid_badge(self.profile, "IDENTITY"))

        identity.badge_type.active = False
        identity.badge_type.save(update_fields=("active",))
        self.assertFalse(has_valid_badge(self.profile, "IDENTITY"))
        self.assertNotIn(identity, get_valid_badges(self.profile))

    def test_sc_clearance_alone_is_not_dbs_and_dbs_requires_identity(self):
        self.make_badge("SC_CLEARANCE")
        dbs = self.make_badge(
            "ENHANCED_DBS",
            certificate_issued_on=date(2024, 3, 1),
        )
        self.assertTrue(has_valid_badge(self.profile, "SC_CLEARANCE"))
        self.assertFalse(has_valid_badge(self.profile, "ENHANCED_DBS"))
        self.assertNotIn(dbs, get_valid_badges(self.profile))

        self.make_badge("IDENTITY")
        self.assertTrue(has_valid_badge(self.profile, "ENHANCED_DBS"))
        self.assertIn(dbs, get_valid_badges(self.profile))

    def test_badges_show_on_public_profile_and_preview_without_private_data(self):
        reviewer = User.objects.create_user(
            email="private.badge.reviewer@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            first_name="Hidden",
            last_name="Reviewer",
        )
        checked_at = timezone.now().replace(year=2024, month=5, day=10)
        for code in (
            "IDENTITY",
            "ENHANCED_DBS",
            "SC_CLEARANCE",
            "QUALIFICATION",
            "TRUSTED_BY_SCHOOL",
        ):
            self.make_badge(
                code,
                evidence="tutor_badge_evidence/private-document.pdf",
                tutor_note="PRIVATE_TUTOR_NOTE",
                reviewed_by=reviewer,
                reviewed_at=checked_at,
                rejection_reason="PRIVATE_REJECTION_REASON",
                certificate_issued_on=(
                    date(2023, 2, 1) if code == "ENHANCED_DBS" else None
                ),
            )

        expected_content = (
            "Identity verified",
            "Enhanced DBS (children&#x27;s barred list)",
            "SC cleared",
            "Qualification verified",
            "Trusted by school",
            "Checked May 2024",
            "Certificate issued February 2023",
            "national security vetting",
            "not a guarantee of safety",
            "not mean every listed qualification was checked",
        )
        for url in (self.public_url(), reverse("tutors:edit_profile")):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            for text in expected_content:
                self.assertContains(response, text)
            for private_value in (
                "PRIVATE_TUTOR_NOTE",
                "PRIVATE_REJECTION_REASON",
                "Hidden Reviewer",
                reviewer.email,
                "private-document.pdf",
            ):
                self.assertNotContains(response, private_value)

    def test_pending_rejected_expired_and_revoked_badges_are_hidden_immediately(self):
        badge_type = self.badge_types["IDENTITY"]
        application = self.make_badge("IDENTITY", status=TutorBadge.Status.PENDING)
        self.assertNotContains(self.client.get(self.public_url()), "Identity verified")
        application.status = TutorBadge.Status.APPROVED
        application.save(update_fields=("status",))
        self.assertContains(self.client.get(self.public_url()), "Identity verified")

        for status in (TutorBadge.Status.REJECTED, TutorBadge.Status.EXPIRED):
            application.status = status
            application.save(update_fields=("status",))
            self.assertNotContains(
                self.client.get(self.public_url()),
                "Identity verified",
            )

        application.status = TutorBadge.Status.APPROVED
        application.save(update_fields=("status",))
        self.assertContains(self.client.get(self.public_url()), "Identity verified")
        application.status = TutorBadge.Status.EXPIRED
        application.save(update_fields=("status",))
        self.assertFalse(has_valid_badge(self.profile, badge_type.code))
        self.assertNotContains(self.client.get(self.public_url()), "Identity verified")

    def test_badge_query_count_is_constant_as_badges_are_added(self):
        self.make_badge("IDENTITY")
        with CaptureQueriesContext(connection) as one_badge_queries:
            response = self.client.get(self.public_url())
        self.assertEqual(response.status_code, 200)

        for code in (
            "ENHANCED_DBS",
            "SC_CLEARANCE",
            "QUALIFICATION",
            "TRUSTED_BY_SCHOOL",
        ):
            self.make_badge(code)
        with CaptureQueriesContext(connection) as multiple_badge_queries:
            response = self.client.get(self.public_url())
        self.assertEqual(response.status_code, 200)

        def badge_query_count(queries):
            return sum(
                "tutors_tutorbadge" in query["sql"]
                for query in queries
            )

        self.assertEqual(badge_query_count(one_badge_queries), 1)
        self.assertEqual(badge_query_count(multiple_badge_queries), 1)


class TutorSearchTests(TestCase):
    def setUp(self):
        self.math = Subject.objects.get(name="Mathematics")
        self.english = Subject.objects.get(name="English")
        self.identity = BadgeType.objects.get(code="IDENTITY")
        self.trusted = BadgeType.objects.get(code="TRUSTED_BY_SCHOOL")

    def create_tutor(
        self,
        name,
        offers,
        *,
        town="",
        online=False,
        in_person=False,
        published=True,
        verified=True,
        active=True,
    ):
        email_slug = name.lower().replace(" ", "-")
        user = User.objects.create_user(
            email=f"{email_slug}@search.example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            first_name=name.split()[0],
            last_name="Teacher",
            email_verified_at=timezone.now() if verified else None,
            is_active=active,
        )
        profile = user.tutor_profile
        profile.summary = f"{name} teaches."
        profile.teaches_online = online
        profile.teaches_in_person = in_person
        profile.town = town
        profile.is_published = published
        profile.save()
        for subject, level, price in offers:
            SubjectOffered.objects.create(
                tutor=profile,
                subject=subject,
                level=level,
                price_per_hour=price,
            )
        return profile

    def add_badge(self, profile, badge_type=None, **overrides):
        defaults = {
            "status": TutorBadge.Status.APPROVED,
            "reviewed_at": timezone.now(),
        }
        defaults.update(overrides)
        return TutorBadge.objects.create(
            tutor=profile,
            badge_type=badge_type or self.identity,
            **defaults,
        )

    def search(self, **params):
        return self.client.get(reverse("tutors:search"), params)

    def add_review(self, profile, rating, *, suspended=False, hidden=False):
        reviewer = User.objects.create_user(
            email=f"reviewer-{profile.pk}-{rating}-{Review.objects.count()}@search.example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
            is_suspended=suspended,
        )
        return Review.objects.create(
            tutor=profile,
            reviewer=reviewer,
            rating=rating,
            text="A review.",
            hidden=hidden,
        )

    def profile_ids(self, response):
        return {profile.pk for profile in response.context["page_obj"].object_list}

    def test_subject_level_and_price_match_the_same_offer_row(self):
        tutor = self.create_tutor(
            "Same Row",
            (
                (self.math, TeachingLevel.A_LEVEL, "20.00"),
                (self.math, TeachingLevel.GCSE, "30.00"),
                (self.english, TeachingLevel.GCSE, "20.00"),
            ),
            online=True,
        )
        expensive_match = self.create_tutor(
            "Price Match",
            (
                (self.math, TeachingLevel.GCSE, "40.00"),
                (self.english, TeachingLevel.GCSE, "20.00"),
            ),
            online=True,
        )

        response = self.search(
            subject=self.math.pk,
            level=TeachingLevel.GCSE,
            maximum_price="25.00",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_obj"].paginator.count, 0)

        response = self.search(
            subject=self.math.pk,
            level=TeachingLevel.A_LEVEL,
            minimum_price="15.00",
            maximum_price="25.00",
        )
        self.assertEqual(self.profile_ids(response), {tutor.pk})
        self.assertEqual(
            response.context["page_obj"].object_list[0].matching_price,
            Decimal("20.00"),
        )
        self.assertContains(response, 'class="row g-4 align-items-start tutor-search-layout"')
        self.assertContains(response, 'class="col-12 col-lg-3"')
        self.assertContains(response, 'class="col-12 col-lg-9"')
        self.assertContains(response, "From £20.00 per hour")
        self.assertContains(response, "Same")
        self.assertContains(response, "Default profile picture")
        self.assertContains(
            response,
            reverse(
                "tutors:public_profile",
                args=(tutor.public_id,),
            ),
        )
        self.assertNotIn(expensive_match.pk, self.profile_ids(response))
        subject_results = self.search(subject=self.math.pk)
        subject_ids = [
            profile.pk
            for profile in subject_results.context["page_obj"].object_list
        ]
        self.assertEqual(subject_ids.count(tutor.pk), 1)

    def test_subject_price_availability_badges_mode_and_town_filters(self):
        matching = self.create_tutor(
            "Math Match",
            [(self.math, TeachingLevel.GCSE, "25.00")],
            town="York",
            in_person=True,
        )
        english = self.create_tutor(
            "English Tutor",
            [(self.english, TeachingLevel.GCSE, "30.00")],
            town="York",
            in_person=True,
        )
        online = self.create_tutor(
            "Online Tutor",
            [(self.math, TeachingLevel.GCSE, "40.00")],
            online=True,
            town="Bristol",
        )
        AvailabilitySlot.objects.create(
            tutor=matching,
            day=AvailabilitySlot.Day.MONDAY,
            period=AvailabilityPeriod.MORNING,
        )
        AvailabilitySlot.objects.create(
            tutor=matching,
            day=AvailabilitySlot.Day.MONDAY,
            period=AvailabilityPeriod.EVENING,
        )
        AvailabilitySlot.objects.create(
            tutor=english,
            day=AvailabilitySlot.Day.TUESDAY,
            period=AvailabilityPeriod.MORNING,
        )
        self.add_badge(matching)
        self.add_badge(matching, self.trusted)
        self.add_badge(english)
        self.add_badge(online)
        self.add_badge(online, self.trusted)

        cases = (
            ({"subject": self.math.pk}, {matching.pk, online.pk}),
            ({"level": TeachingLevel.GCSE}, {matching.pk, english.pk, online.pk}),
            ({"minimum_price": "30.00"}, {english.pk, online.pk}),
            ({"maximum_price": "25.00"}, {matching.pk}),
            ({"day": "0"}, {matching.pk}),
            ({"day": "0", "period": "morning"}, {matching.pk}),
            ({"period": "evening"}, {matching.pk}),
            ({"mode": "online"}, {online.pk}),
            ({"mode": "in_person"}, {matching.pk, english.pk}),
            ({"town": "yOrK"}, {matching.pk, english.pk}),
            ({"badges": [self.trusted.pk]}, {matching.pk, online.pk}),
            (
                {"badges": [self.identity.pk, self.trusted.pk]},
                {matching.pk, online.pk},
            ),
            (
                {
                    "subject": self.math.pk,
                    "maximum_price": "30.00",
                    "day": "0",
                    "period": "morning",
                    "mode": "in_person",
                    "town": "YORK",
                    "badges": [self.identity.pk, self.trusted.pk],
                },
                {matching.pk},
            ),
        )
        for params, expected in cases:
            with self.subTest(filters=params):
                response = self.search(**params)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(self.profile_ids(response), expected)

        day_only = self.search(day="0")
        self.assertEqual(
            [profile.pk for profile in day_only.context["page_obj"].object_list].count(
                matching.pk,
            ),
            1,
        )

    def test_badge_filter_uses_expiry_revocation_and_identity_rules(self):
        expired = self.create_tutor(
            "Expired Badge",
            [(self.math, TeachingLevel.GCSE, "20.00")],
            online=True,
        )
        revoked = self.create_tutor(
            "Revoked Badge",
            [(self.math, TeachingLevel.GCSE, "20.00")],
            online=True,
        )
        dbs_only = self.create_tutor(
            "DBS Without ID",
            [(self.math, TeachingLevel.GCSE, "20.00")],
            online=True,
        )
        valid = self.create_tutor(
            "Valid Badge",
            [(self.math, TeachingLevel.GCSE, "20.00")],
            online=True,
        )
        self.add_badge(
            expired,
            expires_on=timezone.localdate() - timedelta(days=1),
        )
        self.add_badge(revoked, status=TutorBadge.Status.EXPIRED)
        dbs_type = BadgeType.objects.get(code="ENHANCED_DBS")
        self.add_badge(dbs_only, dbs_type)
        self.add_badge(valid)
        self.add_badge(valid, self.trusted)
        self.add_badge(valid, dbs_type)

        response = self.search(badges=[self.identity.pk])
        self.assertEqual(self.profile_ids(response), {valid.pk})
        response = self.search(badges=[dbs_type.pk])
        self.assertEqual(self.profile_ids(response), {valid.pk})
        self.add_badge(valid, status=TutorBadge.Status.REJECTED)
        self.assertEqual(
            self.profile_ids(self.search(badges=[self.trusted.pk])),
            {valid.pk},
        )
        revoked_badge = revoked.badges.get(badge_type=self.identity)
        revoked_badge.status = TutorBadge.Status.APPROVED
        revoked_badge.expires_on = timezone.localdate()
        revoked_badge.save(update_fields=("status", "expires_on"))
        self.assertIn(revoked.pk, self.profile_ids(self.search(badges=[self.identity.pk])))
        revoked_badge.status = TutorBadge.Status.EXPIRED
        revoked_badge.save(update_fields=("status",))
        self.assertNotIn(revoked.pk, self.profile_ids(self.search(badges=[self.identity.pk])))

    def test_search_and_public_profile_share_visibility_rule(self):
        visible = self.create_tutor(
            "Visible Tutor",
            [(self.math, TeachingLevel.GCSE, "20.00")],
            online=True,
        )
        hidden_profiles = (
            self.create_tutor(
                "Unpublished Tutor",
                [(self.math, TeachingLevel.GCSE, "20.00")],
                online=True,
                published=False,
            ),
            self.create_tutor(
                "Unverified Tutor",
                [(self.math, TeachingLevel.GCSE, "20.00")],
                online=True,
                verified=False,
            ),
            self.create_tutor(
                "Inactive Tutor",
                [(self.math, TeachingLevel.GCSE, "20.00")],
                online=True,
                active=False,
            ),
        )
        response = self.search()
        self.assertEqual(self.profile_ids(response), {visible.pk})
        for profile in hidden_profiles:
            self.assertEqual(
                self.client.get(
                    reverse("tutors:public_profile", args=(profile.public_id,)),
                ).status_code,
                404,
            )

    def test_invalid_filters_show_validation_errors_without_server_error(self):
        response = self.search(
            level="invalid-level",
            day="8",
            minimum_price="501.00",
            maximum_price="10.00",
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["page_obj"])
        self.assertIn("level", response.context["form"].errors)
        self.assertIn("day", response.context["form"].errors)
        self.assertIn("minimum_price", response.context["form"].errors)
        self.assertContains(response, 'aria-invalid="true"')
        self.assertContains(response, 'id="id_minimum_price_errors"')
        self.assertContains(response, "Ensure this value is less than or equal to 500.00.")

        response = self.search(minimum_price="40.00", maximum_price="20.00")
        self.assertEqual(response.status_code, 200)
        self.assertIn("maximum_price", response.context["form"].errors)

    def test_pagination_is_stable_and_keeps_filters(self):
        profiles = [
            self.create_tutor(
                f"Pagination Tutor {index:02}",
                [(self.math, TeachingLevel.GCSE, "20.00")],
                online=True,
            )
            for index in range(13)
        ]
        response = self.search(subject=self.math.pk)
        page = response.context["page_obj"]
        self.assertEqual(page.paginator.per_page, 12)
        self.assertEqual(page.paginator.count, 13)
        self.assertTrue(page.has_next())
        first_page_ids = [profile.pk for profile in page.object_list]
        self.assertEqual(first_page_ids[0], profiles[-1].pk)
        self.assertEqual(len(first_page_ids), len(set(first_page_ids)))

        next_response = self.search(
            subject=self.math.pk,
            page=page.next_page_number(),
        )
        self.assertEqual(
            next_response.context["page_obj"].paginator.count,
            13,
        )
        second_page_ids = [
            profile.pk
            for profile in next_response.context["page_obj"].object_list
        ]
        self.assertEqual(len(second_page_ids), 1)
        self.assertFalse(set(first_page_ids) & set(second_page_ids))
        self.assertContains(response, f"subject={self.math.pk}&amp;page=2")
        self.assertEqual(set(first_page_ids + second_page_ids), {p.pk for p in profiles})

    def test_result_query_count_is_flat_as_tutors_are_added(self):
        first = self.create_tutor(
            "One Result",
            [(self.math, TeachingLevel.GCSE, "20.00")],
            online=True,
        )
        self.add_review(first, 4)
        with CaptureQueriesContext(connection) as one_queries:
            one_response = self.search(subject=self.math.pk)
        self.assertEqual(one_response.status_code, 200)

        for index in range(8):
            profile = self.create_tutor(
                f"More Result {index}",
                [(self.math, TeachingLevel.GCSE, "20.00")],
                online=True,
            )
            self.add_badge(profile)
            self.add_review(profile, 4)
            self.add_review(profile, 5)
        with CaptureQueriesContext(connection) as many_queries:
            many_response = self.search(subject=self.math.pk)
        self.assertEqual(many_response.status_code, 200)
        self.assertEqual(len(one_queries), len(many_queries))
        self.assertEqual(many_response.context["page_obj"].paginator.count, 9)

    def test_price_sorting_uses_filtered_card_price_and_stable_ties(self):
        cheaper = self.create_tutor(
            "Cheaper Tutor",
            [
                (self.math, TeachingLevel.GCSE, "12.00"),
                (self.english, TeachingLevel.GCSE, "8.00"),
            ],
            online=True,
        )
        tied_first = self.create_tutor(
            "Tie First Tutor",
            [(self.math, TeachingLevel.GCSE, "20.00")],
            online=True,
        )
        tied_second = self.create_tutor(
            "Tie Second Tutor",
            [(self.math, TeachingLevel.GCSE, "20.00")],
            online=True,
        )
        pricier = self.create_tutor(
            "Pricier Tutor",
            [(self.math, TeachingLevel.GCSE, "30.00")],
            online=True,
        )
        tie_stamp = timezone.now() - timedelta(days=5)
        TutorProfile.objects.filter(pk=tied_first.pk).update(created_at=tie_stamp)
        TutorProfile.objects.filter(pk=tied_second.pk).update(created_at=tie_stamp)

        search_user = User.objects.create_user(
            email="search-sort-user@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
        )
        record_legal_acceptance(search_user)
        self.client.force_login(search_user)
        low_response = self.search(sort="price_low", subject=self.math.pk)
        low_ids = [
            profile.pk
            for profile in low_response.context["page_obj"].object_list
        ]
        self.assertEqual(
            low_ids,
            [cheaper.pk, tied_second.pk, tied_first.pk, pricier.pk],
        )
        self.assertEqual(
            low_response.context["page_obj"].object_list[0].matching_price,
            Decimal("12.00"),
        )

        high_ids = [
            profile.pk
            for profile in self.search(
                sort="price_high",
                subject=self.math.pk,
            ).context["page_obj"].object_list
        ]
        self.assertEqual(
            high_ids,
            [pricier.pk, tied_second.pk, tied_first.pk, cheaper.pk],
        )
        self.assertEqual(
            self.search(sort="invalid").context["form"].cleaned_data["sort"],
            "newest",
        )
        low_page = self.search(
            sort="price_low",
            subject=self.math.pk,
            page="1",
        )
        self.assertContains(low_page, "sort=price_low")
        self.assertContains(low_page, f"subject={self.math.pk}")

    def test_sort_ties_remain_stable_across_pages(self):
        profiles = [
            self.create_tutor(
                f"Price Tie {index:02}",
                [(self.math, TeachingLevel.GCSE, "20.00")],
                online=True,
            )
            for index in range(13)
        ]
        ordered_expected = sorted(profiles, key=lambda profile: profile.pk, reverse=True)
        first = self.search(sort="price_low")
        self.assertEqual(first.context["page_obj"].paginator.count, 13)
        self.assertEqual(
            [profile.pk for profile in first.context["page_obj"].object_list],
            [profile.pk for profile in ordered_expected[:12]],
        )
        second = self.search(sort="price_low", page="2")
        self.assertEqual(
            [profile.pk for profile in second.context["page_obj"].object_list],
            [profile.pk for profile in ordered_expected[12:]],
        )

    def test_rating_filter_highest_rated_sort_and_review_visibility(self):
        top_with_more_reviews = self.create_tutor(
            "Top Tutor",
            [(self.math, TeachingLevel.GCSE, "25.00")],
            online=True,
        )
        top_with_fewer_reviews = self.create_tutor(
            "Also Top",
            [(self.math, TeachingLevel.GCSE, "20.00")],
            online=True,
        )
        lower_rated = self.create_tutor(
            "Lower Rated",
            [(self.math, TeachingLevel.GCSE, "30.00")],
            online=True,
        )
        unreviewed = self.create_tutor(
            "Unreviewed",
            [(self.math, TeachingLevel.GCSE, "15.00")],
            online=True,
        )
        self.add_review(top_with_more_reviews, 5)
        self.add_review(top_with_more_reviews, 5)
        self.add_review(top_with_fewer_reviews, 5)
        self.add_review(lower_rated, 4)
        self.add_review(lower_rated, 5, hidden=True)
        self.add_review(lower_rated, 1, suspended=True)

        response = self.search(
            sort="rating_high",
            subject=self.math.pk,
        )
        profiles = response.context["page_obj"].object_list
        self.assertEqual(
            [profile.pk for profile in profiles],
            [
                top_with_more_reviews.pk,
                top_with_fewer_reviews.pk,
                lower_rated.pk,
                unreviewed.pk,
            ],
        )
        lower = next(profile for profile in profiles if profile.pk == lower_rated.pk)
        self.assertEqual(lower.average_rating, Decimal("4"))
        self.assertEqual(lower.review_count, 1)
        self.assertContains(response, "4.0 out of 5")
        self.assertContains(response, "No reviews yet")

        filtered = self.search(
            sort="rating_high",
            subject=self.math.pk,
            minimum_rating="4.5",
        )
        self.assertEqual(
            [profile.pk for profile in filtered.context["page_obj"].object_list],
            [top_with_more_reviews.pk, top_with_fewer_reviews.pk],
        )
        invalid_rating = self.search(minimum_rating="5.1")
        self.assertIn("minimum_rating", invalid_rating.context["form"].errors)
        self.assertEqual(
            self.search(sort="unknown").context["form"].cleaned_data["sort"],
            "newest",
        )

    def test_highest_rating_ties_are_stable_across_pages(self):
        profiles = [
            self.create_tutor(
                f"Rating Tie {index:02}",
                [(self.math, TeachingLevel.GCSE, "20.00")],
                online=True,
            )
            for index in range(13)
        ]
        for profile in profiles:
            self.add_review(profile, 4)
        TutorProfile.objects.filter(
            pk__in=[profile.pk for profile in profiles],
        ).update(created_at=timezone.now() - timedelta(days=1))
        expected = sorted(
            (profile.pk for profile in profiles),
            reverse=True,
        )

        first = self.search(sort="rating_high", minimum_rating="4.0")
        self.assertEqual(first.context["page_obj"].paginator.count, 13)
        self.assertEqual(
            [profile.pk for profile in first.context["page_obj"].object_list],
            expected[:12],
        )
        second = self.search(
            sort="rating_high",
            minimum_rating="4.0",
            page="2",
        )
        self.assertEqual(
            [profile.pk for profile in second.context["page_obj"].object_list],
            expected[12:],
        )


class FavouriteTests(TestCase):
    def setUp(self):
        self.tutor = User.objects.create_user(
            email="favourite-target@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            first_name="Target",
            last_name="Tutor",
            email_verified_at=timezone.now(),
        )
        self.profile = self.tutor.tutor_profile
        self.profile.is_published = True
        self.profile.teaches_online = True
        self.profile.save(update_fields=("is_published", "teaches_online"))
        self.subject = Subject.objects.get(name="Mathematics")
        SubjectOffered.objects.create(
            tutor=self.profile,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            price_per_hour="20.00",
        )
        self.student = User.objects.create_user(
            email="favourite.student@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
        )
        self.other_user = User.objects.create_user(
            email="favourite.other@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
        )

    def toggle_url(self):
        return reverse("tutors:toggle_favourite", kwargs={"tutor_id": self.profile.pk})

    def test_add_remove_are_post_only_idempotent_and_safe_from_external_redirects(self):
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(self.toggle_url()).status_code, 405)
        response = self.client.post(
            self.toggle_url(),
            {"action": "add", "next": "https://evil.example/"},
        )
        self.assertRedirects(
            response,
            reverse("tutors:public_profile", args=(self.profile.public_id,)),
        )
        self.assertEqual(
            Favourite.objects.filter(user=self.student, tutor=self.profile).count(),
            1,
        )
        response = self.client.post(
            self.toggle_url(),
            {"action": "add", "next": reverse("tutors:search")},
        )
        self.assertRedirects(response, reverse("tutors:search"))
        self.assertEqual(
            Favourite.objects.filter(user=self.student, tutor=self.profile).count(),
            1,
        )
        response = self.client.post(
            self.toggle_url(),
            {"action": "remove", "next": reverse("tutors:search")},
        )
        self.assertRedirects(response, reverse("tutors:search"))
        self.assertFalse(
            Favourite.objects.filter(user=self.student, tutor=self.profile).exists()
        )
        self.client.post(self.toggle_url(), {"action": "remove"})
        self.assertFalse(
            Favourite.objects.filter(user=self.student, tutor=self.profile).exists()
        )

    def test_own_tutor_profile_cannot_be_favourited(self):
        self.client.force_login(self.tutor)
        response = self.client.post(self.toggle_url(), {"action": "add"})
        self.assertRedirects(
            response,
            reverse("tutors:public_profile", args=(self.profile.public_id,)),
        )
        self.assertFalse(Favourite.objects.filter(tutor=self.profile).exists())

    def test_favourites_are_private_and_hide_profiles_that_are_no_longer_public(self):
        Favourite.objects.create(user=self.student, tutor=self.profile)
        private_tutor = User.objects.create_user(
            email="hidden-favourite-target@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        hidden_profile = private_tutor.tutor_profile
        hidden_profile.teaches_online = True
        hidden_profile.save(update_fields=("teaches_online",))
        SubjectOffered.objects.create(
            tutor=hidden_profile,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            price_per_hour="15.00",
        )
        Favourite.objects.create(user=self.student, tutor=hidden_profile)

        self.client.force_login(self.student)
        response = self.client.get(reverse("tutors:my_favourites"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [profile.pk for profile in response.context["page_obj"].object_list],
            [self.profile.pk],
        )
        self.assertContains(response, "Target")
        self.assertContains(response, "Remove from favourites")
        self.assertContains(response, "Saved tutors")
        self.assertContains(response, "Browse tutors")
        self.assertContains(response, 'class="card tutor-result h-100"')

        self.client.force_login(self.other_user)
        response = self.client.get(reverse("tutors:my_favourites"))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["page_obj"].object_list)
        self.assertNotContains(response, "Target")
        self.assertContains(response, "No saved tutors yet")

    def test_anonymous_user_sees_login_link_and_profile_favourite_state_is_annotated(self):
        response = self.client.get(reverse("tutors:search"))
        self.assertContains(response, "Log in to save")
        self.client.force_login(self.student)
        self.assertContains(
            self.client.get(
                reverse("tutors:public_profile", args=(self.profile.public_id,)),
            ),
            "Save to favourites",
        )
        Favourite.objects.create(user=self.student, tutor=self.profile)
        profile_response = self.client.get(
            reverse("tutors:public_profile", args=(self.profile.public_id,)),
        )
        self.assertContains(profile_response, "Remove from favourites")

    def test_favourite_state_and_list_queries_do_not_grow_per_tutor(self):
        Favourite.objects.create(user=self.student, tutor=self.profile)
        self.client.force_login(self.student)
        # Search cards use a correlated exists annotation rather than per-card lookups.
        with CaptureQueriesContext(connection) as single_search:
            self.client.get(reverse("tutors:search"))
        with CaptureQueriesContext(connection) as single_favourites:
            self.client.get(reverse("tutors:my_favourites"))
        extra_tutors = []
        for index in range(6):
            tutor = User.objects.create_user(
                email=f"flat-query-favourite-{index}@example.com",
                role=User.Role.TUTOR,
                password="Valid-password-123",
                email_verified_at=timezone.now(),
            )
            profile = tutor.tutor_profile
            profile.is_published = True
            profile.teaches_online = True
            profile.save(update_fields=("is_published", "teaches_online"))
            SubjectOffered.objects.create(
                tutor=profile,
                subject=self.subject,
                level=TeachingLevel.GCSE,
                price_per_hour="20.00",
            )
            Favourite.objects.create(user=self.student, tutor=profile)
            extra_tutors.append(tutor)
        with CaptureQueriesContext(connection) as many_search:
            self.client.get(reverse("tutors:search"))
        with CaptureQueriesContext(connection) as many_favourites:
            response = self.client.get(reverse("tutors:my_favourites"))
        self.assertEqual(response.context["page_obj"].paginator.count, 7)
        self.assertEqual(len(single_search), len(many_search))
        self.assertEqual(len(single_favourites), len(many_favourites))


class SubjectOfferTests(TestCase):
    def setUp(self):
        self.tutor = User.objects.create_user(
            email="subject-offer.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        self.profile = self.tutor.tutor_profile
        self.client.force_login(self.tutor)
        self.mathematics = Subject.objects.get(name="Mathematics")
        self.english = Subject.objects.get(name="English")

    def offer_data(self, subject=None, level=TeachingLevel.GCSE, price="25.00"):
        return {
            "subject": (subject or self.mathematics).pk,
            "level": level,
            "price_per_hour": price,
        }

    def publish_data(self):
        return {
            "summary": "Supportive tutor for all learners",
            "about": "I provide patient and clear lessons.",
            "teaches_online": "on",
            "teaches_in_person": "",
            "town": "",
            "is_published": "on",
            "confirm_adult": "on",
        }

    def add_offer(self, data=None, **overrides):
        response = self.client.post(
            reverse("tutors:subject_offer_add"),
            data or self.offer_data(**overrides),
        )
        self.assertRedirects(response, reverse("tutors:edit_profile"))
        return SubjectOffered.objects.filter(tutor=self.profile).latest("pk")

    def test_valid_duplicate_and_out_of_range_prices(self):
        self.add_offer()
        duplicate = self.client.post(
            reverse("tutors:subject_offer_add"),
            self.offer_data(),
        )
        self.assertEqual(duplicate.status_code, 200)
        self.assertIn(
            "You already offer this subject at this level.",
            duplicate.context["form"].errors["level"],
        )
        self.assertEqual(SubjectOffered.objects.filter(tutor=self.profile).count(), 1)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SubjectOffered.objects.create(
                    tutor=self.profile,
                    subject=self.mathematics,
                    level=TeachingLevel.GCSE,
                    price_per_hour="25.00",
                )

        for price in ("0.99", "500.01"):
            with self.subTest(price=price):
                form = SubjectOfferedForm(
                    self.offer_data(subject=self.english, price=price),
                    tutor=self.profile,
                )
                self.assertFalse(form.is_valid())
                self.assertIn("price_per_hour", form.errors)

        for price in (Decimal("0.99"), Decimal("500.01")):
            with self.subTest(database_price=price):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        SubjectOffered.objects.create(
                            tutor=self.profile,
                            subject=self.english,
                            level=TeachingLevel.GCSE,
                            price_per_hour=price,
                        )

    def test_new_offers_can_only_use_active_subjects(self):
        inactive_subject = Subject.objects.create(
            name="Inactive subject offer",
            active=False,
        )
        response = self.client.post(
            reverse("tutors:subject_offer_add"),
            self.offer_data(subject=inactive_subject),
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("subject", response.context["form"].errors)

    def test_only_the_owner_can_edit_or_delete_offers_and_other_roles_are_refused(self):
        offer = self.add_offer()
        edit_url = reverse(
            "tutors:subject_offer_edit",
            kwargs={"offer_id": offer.pk},
        )
        delete_url = reverse(
            "tutors:subject_offer_delete",
            kwargs={"offer_id": offer.pk},
        )
        other_tutor = User.objects.create_user(
            email="other-subject-offer.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        self.client.force_login(other_tutor)
        self.assertEqual(self.client.get(edit_url).status_code, 404)
        self.assertEqual(self.client.get(delete_url).status_code, 404)

        for role in (User.Role.STUDENT, User.Role.PARENT):
            user = User.objects.create_user(
                email=f"{role.lower()}-subject-offer@example.com",
                role=role,
                password="Valid-password-123",
            )
            with self.subTest(role=role):
                self.client.force_login(user)
                self.assertEqual(
                    self.client.get(reverse("tutors:subject_offer_add")).status_code,
                    403,
                )
                self.assertEqual(self.client.get(edit_url).status_code, 403)
                self.assertEqual(self.client.get(delete_url).status_code, 403)

    def test_lowest_price_updates_after_add_edit_and_delete(self):
        first = self.add_offer(price="25.00")
        preview = self.client.get(reverse("tutors:edit_profile"))
        self.assertEqual(preview.context["lowest_price"], Decimal("25.00"))
        self.assertContains(preview, "From £25.00 per hour")
        self.assertContains(preview, "Mathematics")
        self.assertContains(preview, "GCSE")
        second = self.add_offer(
            self.offer_data(subject=self.english, price="12.00"),
        )
        self.profile.is_published = True
        self.profile.save(update_fields=("is_published",))

        public_url = reverse(
            "tutors:public_profile",
            args=(self.profile.public_id,),
        )
        response = self.client.get(public_url)
        self.assertContains(response, "From £12.00 per hour")
        self.assertContains(response, "Mathematics")
        self.assertContains(response, "GCSE")
        self.assertContains(response, "£25.00 per hour")
        self.assertContains(response, "English")
        self.assertContains(response, "£12.00 per hour")

        edit_url = reverse(
            "tutors:subject_offer_edit",
            kwargs={"offer_id": second.pk},
        )
        response = self.client.post(
            edit_url,
            self.offer_data(subject=self.english, price="30.00"),
        )
        self.assertRedirects(response, reverse("tutors:edit_profile"))
        self.assertEqual(
            self.client.get(reverse("tutors:edit_profile")).context["lowest_price"],
            Decimal("25.00"),
        )

        delete_url = reverse(
            "tutors:subject_offer_delete",
            kwargs={"offer_id": first.pk},
        )
        response = self.client.post(delete_url, {"confirm_delete": "on"})
        self.assertRedirects(response, reverse("tutors:edit_profile"))
        self.assertEqual(
            self.client.get(reverse("tutors:edit_profile")).context["lowest_price"],
            Decimal("30.00"),
        )

    def test_publishing_requires_an_offer_and_deleting_the_last_unpublishes(self):
        profile_url = reverse("tutors:edit_profile")
        response = self.client.post(profile_url, self.publish_data())
        self.assertEqual(response.status_code, 200)
        self.assertIn("is_published", response.context["form"].errors)
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.is_published)

        offer = self.add_offer()
        response = self.client.post(profile_url, self.publish_data())
        self.assertRedirects(response, profile_url)
        self.profile.refresh_from_db()
        self.assertTrue(self.profile.is_published)

        delete_url = reverse(
            "tutors:subject_offer_delete",
            kwargs={"offer_id": offer.pk},
        )
        confirmation = self.client.get(delete_url)
        self.assertContains(confirmation, "will unpublish your profile")
        incomplete_confirmation = self.client.post(delete_url, {})
        self.assertEqual(incomplete_confirmation.status_code, 200)
        self.assertTrue(SubjectOffered.objects.filter(pk=offer.pk).exists())
        response = self.client.post(delete_url, {"confirm_delete": "on"})
        self.assertRedirects(response, profile_url)
        self.profile.refresh_from_db()
        self.assertFalse(self.profile.is_published)


class AvailabilityTests(TestCase):
    def setUp(self):
        self.tutor = User.objects.create_user(
            email="availability.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        self.profile = self.tutor.tutor_profile
        self.client.force_login(self.tutor)

    def slot_post_data(self, slots):
        return {
            availability_slot_field_name(day, period): "on"
            for day, period in slots
        }

    def test_saving_changing_and_clearing_slots(self):
        edit_url = reverse("tutors:edit_availability")
        selected = {
            (AvailabilitySlot.Day.MONDAY, AvailabilityPeriod.MORNING),
            (AvailabilitySlot.Day.THURSDAY, AvailabilityPeriod.EVENING),
        }
        response = self.client.post(edit_url, self.slot_post_data(selected))
        self.assertRedirects(response, reverse("tutors:edit_profile"))
        stored = set(
            AvailabilitySlot.objects.filter(tutor=self.profile).values_list(
                "day",
                "period",
            )
        )
        self.assertEqual(stored, selected)

        updated = {(AvailabilitySlot.Day.TUESDAY, AvailabilityPeriod.AFTERNOON)}
        response = self.client.post(edit_url, self.slot_post_data(updated))
        self.assertRedirects(response, reverse("tutors:edit_profile"))
        stored = set(
            AvailabilitySlot.objects.filter(tutor=self.profile).values_list(
                "day",
                "period",
            )
        )
        self.assertEqual(stored, updated)

        response = self.client.post(edit_url, {})
        self.assertRedirects(response, reverse("tutors:edit_profile"))
        self.assertFalse(AvailabilitySlot.objects.filter(tutor=self.profile).exists())

    def test_grid_has_twenty_one_checkboxes_and_period_help_text(self):
        response = self.client.get(reverse("tutors:edit_availability"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content.count(b'type="checkbox"'), 21)
        self.assertContains(response, "morning 06:00-12:00")
        self.assertContains(response, "afternoon 12:00-17:00")
        self.assertContains(response, "evening 17:00-21:00")
        self.assertContains(response, "UK local time")

    def test_invalid_day_period_and_checkbox_values_are_rejected(self):
        invalid_posts = (
            {"slot_7_morning": "on"},
            {"day": "8", "period": "morning"},
            {"slot_0_morning": "unexpected"},
        )
        for data in invalid_posts:
            with self.subTest(data=data):
                response = self.client.post(
                    reverse("tutors:edit_availability"),
                    data,
                )
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context["form"].non_field_errors())
                self.assertFalse(
                    AvailabilitySlot.objects.filter(tutor=self.profile).exists()
                )

        form = AvailabilityGridForm(
            {"slot_0_morning": "on", "slot_0_morning_extra": "on"}
        )
        self.assertFalse(form.is_valid())

    def test_database_rejects_duplicate_and_invalid_slot_values(self):
        slot = AvailabilitySlot.objects.create(
            tutor=self.profile,
            day=AvailabilitySlot.Day.MONDAY,
            period=AvailabilityPeriod.MORNING,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                AvailabilitySlot.objects.create(
                    tutor=self.profile,
                    day=slot.day,
                    period=slot.period,
                )
        for day, period in (
            (7, AvailabilityPeriod.MORNING),
            (AvailabilitySlot.Day.MONDAY, "overnight"),
        ):
            with self.subTest(day=day, period=period):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        AvailabilitySlot.objects.create(
                            tutor=self.profile,
                            day=day,
                            period=period,
                        )

    def test_other_roles_are_refused_and_tutor_id_tampering_is_ignored(self):
        other_tutor = User.objects.create_user(
            email="another-availability.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        other_slot = AvailabilitySlot.objects.create(
            tutor=other_tutor.tutor_profile,
            day=AvailabilitySlot.Day.SUNDAY,
            period=AvailabilityPeriod.EVENING,
        )
        response = self.client.post(
            reverse("tutors:edit_availability"),
            {
                **self.slot_post_data(
                    {(AvailabilitySlot.Day.MONDAY, AvailabilityPeriod.MORNING)}
                ),
                "tutor": other_tutor.pk,
            },
        )
        self.assertRedirects(response, reverse("tutors:edit_profile"))
        self.assertEqual(
            list(
                AvailabilitySlot.objects.filter(tutor=other_tutor.tutor_profile)
                .values_list("day", "period")
            ),
            [(other_slot.day, other_slot.period)],
        )
        self.assertTrue(
            AvailabilitySlot.objects.filter(
                tutor=self.profile,
                day=AvailabilitySlot.Day.MONDAY,
                period=AvailabilityPeriod.MORNING,
            ).exists()
        )

        for role in (User.Role.STUDENT, User.Role.PARENT):
            user = User.objects.create_user(
                email=f"{role.lower()}-availability@example.com",
                role=role,
                password="Valid-password-123",
            )
            with self.subTest(role=role):
                self.client.force_login(user)
                response = self.client.post(
                    reverse("tutors:edit_availability"),
                    self.slot_post_data(
                        {(AvailabilitySlot.Day.FRIDAY, AvailabilityPeriod.AFTERNOON)}
                    ),
                )
                self.assertEqual(response.status_code, 403)

    def test_public_and_preview_grids_show_availability_and_empty_state(self):
        self.profile.is_published = True
        self.profile.save(update_fields=("is_published",))
        public_url = reverse(
            "tutors:public_profile",
            args=(self.profile.public_id,),
        )
        empty_preview = self.client.get(reverse("tutors:edit_profile"))
        self.assertContains(empty_preview, "Availability not set")
        self.client.logout()
        response = self.client.get(public_url)
        self.assertContains(response, "Availability has not been added yet")

        AvailabilitySlot.objects.create(
            tutor=self.profile,
            day=AvailabilitySlot.Day.WEDNESDAY,
            period=AvailabilityPeriod.EVENING,
        )
        response = self.client.get(public_url)
        self.assertContains(response, "Wednesday, Evening: Available")
        self.assertContains(response, "Not available")
        self.assertContains(response, 'class="availability-indicator is-available"')
        self.assertContains(response, 'class="availability-indicator is-unavailable"')
        self.assertContains(response, '<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">')
        self.assertNotContains(response, 'type="checkbox"')

        self.client.force_login(self.tutor)
        preview = self.client.get(reverse("tutors:edit_profile"))
        self.assertContains(preview, "Wednesday, Evening: Available")
        self.assertContains(preview, "Not available")

    def test_public_grid_loads_slots_with_one_query(self):
        AvailabilitySlot.objects.create(
            tutor=self.profile,
            day=AvailabilitySlot.Day.MONDAY,
            period=AvailabilityPeriod.MORNING,
        )
        public_url = reverse(
            "tutors:public_profile",
            args=(self.profile.public_id,),
        )
        self.profile.is_published = True
        self.profile.save(update_fields=("is_published",))
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(public_url)
        self.assertEqual(response.status_code, 200)
        availability_queries = [
            query
            for query in queries
            if "tutors_availabilityslot" in query["sql"]
        ]
        self.assertEqual(len(availability_queries), 1)
