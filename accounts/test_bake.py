from io import StringIO

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import ParentLink, StudentProfile
from bookings.models import Lesson, RescheduleRequest
from bookings.services import accept_lesson_request
from community.models import ContactEnquiry, TutorQuestion
from tutors.models import Education, TutorBadge, TutorProfile


@override_settings(DEBUG=True)
class BakeCommandTests(TestCase):
    def test_creates_idempotent_sample_data_for_every_project_model(self):
        call_command("bake", stdout=StringIO())
        models = [
            model
            for model in apps.get_models()
            if model._meta.app_label
            in {"accounts", "bookings", "community", "notifications", "payments", "tutors"}
            and not model._meta.abstract
            and not model._meta.proxy
        ]
        model_counts = {model: model.objects.count() for model in models}

        self.assertEqual(
            get_user_model().objects.filter(role=get_user_model().Role.TUTOR).count(),
            5,
        )
        self.assertEqual(TutorProfile.objects.count(), 5)
        self.assertEqual(StudentProfile.objects.count(), 10)
        self.assertGreater(ParentLink.objects.count(), 0)
        completed_lesson = Lesson.objects.filter(
            status=Lesson.Status.COMPLETED,
        ).first()
        self.assertIsNotNone(completed_lesson)
        self.assertLess(completed_lesson.created_at, completed_lesson.start_at)
        self.assertTrue(
            all(
                question.created_at < question.answered_at
                for question in TutorQuestion.objects.exclude(answered_at__isnull=True)
            )
        )
        self.assertTrue(
            all(
                enquiry.created_at <= enquiry.handled_at
                for enquiry in ContactEnquiry.objects.filter(handled=True)
            )
        )
        self.assertTrue(
            all(
                request.created_at < request.responded_at
                for request in RescheduleRequest.objects.exclude(
                    responded_at__isnull=True
                )
            )
        )
        self.assertTrue(
            all(
                model.objects.exists()
                for model in models
                if model._meta.model_name
                in {
                    "availabilityslot",
                    "communitycomment",
                    "conversation",
                    "education",
                    "favourite",
                    "lesson",
                    "legalacceptance",
                    "message",
                    "notification",
                    "paymententry",
                    "paymentreceipt",
                    "review",
                    "subjectoffered",
                    "tutorbadge",
                    "tutorquestion",
                }
            )
        )

        call_command("bake", stdout=StringIO())

        self.assertEqual(
            {model: model.objects.count() for model in models},
            model_counts,
        )

    def test_creates_future_lesson_requests_visible_and_actionable_by_each_tutor(self):
        call_command("bake", stdout=StringIO())
        tutor = get_user_model().objects.get(
            email__endswith="42-tutor-1@example.test",
        )
        lesson = Lesson.objects.get(
            tutor=tutor.tutor_profile,
            status=Lesson.Status.REQUESTED,
        )

        self.assertGreater(lesson.start_at, timezone.now())
        self.assertIn(
            lesson.subject_id,
            tutor.tutor_profile.subject_offers.values_list("subject_id", flat=True),
        )

        self.client.force_login(tutor)
        response = self.client.get(reverse("bookings:lesson_requests"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, lesson.student.public_name)
        self.assertContains(response, "Accept")
        self.assertContains(response, "Decline")

        accepted = accept_lesson_request(
            lesson_id=lesson.pk,
            tutor_user=tutor,
        )
        self.assertEqual(accepted.status, Lesson.Status.CONFIRMED)

    def test_role_and_per_user_targets_are_configurable(self):
        call_command(
            "bake",
            tutors=2,
            students=3,
            parents=1,
            admins=0,
            education_per_tutor=1,
            favourites_per_student=1,
            badges_per_tutor=1,
            subject_offers_per_tutor=2,
            availability_slots_per_tutor=3,
            lesson_requests_per_tutor=0,
            stdout=StringIO(),
        )

        self.assertEqual(TutorProfile.objects.count(), 2)
        self.assertEqual(StudentProfile.objects.count(), 3)
        self.assertEqual(Education.objects.count(), 2)
        self.assertEqual(TutorBadge.objects.count(), 2)
        self.assertEqual(
            get_user_model().objects.filter(role=get_user_model().Role.PARENT).count(),
            1,
        )
        self.assertEqual(Lesson.objects.filter(status=Lesson.Status.REQUESTED).count(), 0)

        youngest_allowed_birth_date = timezone.localdate().replace(
            year=timezone.localdate().year - 13,
        )
        self.assertTrue(
            all(
                profile.date_of_birth <= youngest_allowed_birth_date
                for profile in StudentProfile.objects.all()
            )
        )

    @override_settings(DEBUG=False)
    def test_refuses_to_run_when_debug_is_disabled(self):
        from django.core.management.base import CommandError

        with self.assertRaisesMessage(
            CommandError,
            "Demo data can only be generated when DEBUG=True.",
        ):
            call_command("bake", stdout=StringIO())

        self.assertFalse(
            get_user_model().objects.filter(email__endswith="@example.test").exists()
        )
