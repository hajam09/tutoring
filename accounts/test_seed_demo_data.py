from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from accounts.models import ParentLink, StudentProfile
from tutors.models import (
    AvailabilitySlot,
    Education,
    Favourite,
    SubjectOffered,
    TutorProfile,
    TutorQualification,
)


class SeedDemoDataCommandTests(TestCase):
    @override_settings(DEBUG=True)
    def test_creates_demo_accounts_and_related_profiles_idempotently(self):
        call_command(
            "seed_demo_data",
            users=6,
            password="demo-password",
            seed=23,
            verbosity=0,
        )
        call_command(
            "seed_demo_data",
            users=6,
            password="demo-password",
            seed=23,
            verbosity=0,
        )

        user_model = get_user_model()
        demo_users = user_model.objects.filter(email__endswith="@example.invalid")
        self.assertEqual(demo_users.count(), 6)
        self.assertEqual(
            demo_users.filter(role=user_model.Role.TUTOR).count(),
            1,
        )
        self.assertEqual(
            demo_users.filter(role=user_model.Role.STUDENT).count(),
            4,
        )
        self.assertEqual(
            demo_users.filter(role=user_model.Role.PARENT).count(),
            1,
        )
        self.assertEqual(
            demo_users.filter(role=user_model.Role.ADMIN).count(),
            0,
        )

        tutors = TutorProfile.objects.filter(user__in=demo_users)
        self.assertEqual(tutors.count(), 1)
        self.assertTrue(tutors.get().is_published)
        self.assertTrue(SubjectOffered.objects.filter(tutor__in=tutors).exists())
        self.assertTrue(Education.objects.filter(tutor__in=tutors).exists())
        self.assertTrue(
            TutorQualification.objects.filter(tutor__in=tutors).exists()
        )
        self.assertTrue(AvailabilitySlot.objects.filter(tutor__in=tutors).exists())
        self.assertEqual(
            StudentProfile.objects.filter(user__in=demo_users).count(),
            4,
        )
        self.assertTrue(
            ParentLink.objects.filter(
                student__in=demo_users,
                status=ParentLink.Status.APPROVED,
            ).exists()
        )
        self.assertTrue(Favourite.objects.filter(user__in=demo_users).exists())

    @override_settings(DEBUG=False)
    def test_refuses_to_run_when_debug_is_disabled(self):
        with self.assertRaisesMessage(
            CommandError,
            "Demo data can only be generated when DEBUG=True.",
        ):
            call_command("seed_demo_data", users=3, verbosity=0)

        self.assertFalse(
            get_user_model()
            .objects.filter(email__endswith="@example.invalid")
            .exists()
        )

    @override_settings(DEBUG=True)
    def test_rejects_invalid_user_count_before_creating_accounts(self):
        with self.assertRaisesMessage(
            CommandError,
            "--users must be between 3 and 1000.",
        ):
            call_command("seed_demo_data", users=2, verbosity=0)

        self.assertFalse(
            get_user_model()
            .objects.filter(email__endswith="@example.invalid")
            .exists()
        )
