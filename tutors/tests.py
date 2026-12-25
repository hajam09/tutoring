from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .forms import TutorProfileForm
from .models import TeachingFeature, TutorProfile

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
