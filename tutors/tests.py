from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .forms import EducationForm, TutorProfileForm
from .models import Education, TeachingFeature, TutorProfile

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

    def test_publishing_and_unpublishing_profile(self):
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

        unverified = User.objects.create_user(
            email="unverified@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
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
        self.assertNotContains(response, str(self.profile.public_id))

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
