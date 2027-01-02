from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from accounts.management.commands.bake import SAMPLE_COUNT
from accounts.models import ParentLink, StudentProfile
from tutors.models import (
    AvailabilitySlot,
    Education,
    Favourite,
    SubjectOffered,
    TutorProfile,
    TutorQualification,
)


class BakeCommandIdempotencyTests(TestCase):
    @override_settings(DEBUG=True)
    def test_creates_demo_accounts_and_related_profiles_idempotently(self):
        call_command(
            "bake",
            verbosity=0,
        )
        call_command(
            "bake",
            verbosity=0,
        )

        user_model = get_user_model()
        demo_users = user_model.objects.filter(email__startswith="bake-")
        self.assertEqual(demo_users.count(), SAMPLE_COUNT * 4)
        self.assertEqual(
            demo_users.filter(role=user_model.Role.TUTOR).count(),
            SAMPLE_COUNT,
        )
        self.assertEqual(
            demo_users.filter(role=user_model.Role.STUDENT).count(),
            SAMPLE_COUNT,
        )
        self.assertEqual(
            demo_users.filter(role=user_model.Role.PARENT).count(),
            SAMPLE_COUNT,
        )
        self.assertEqual(
            demo_users.filter(role=user_model.Role.ADMIN).count(),
            SAMPLE_COUNT,
        )

        tutors = TutorProfile.objects.filter(user__in=demo_users)
        self.assertEqual(tutors.count(), SAMPLE_COUNT)
        self.assertTrue(all(tutor.is_published for tutor in tutors))
        self.assertTrue(SubjectOffered.objects.filter(tutor__in=tutors).exists())
        self.assertTrue(Education.objects.filter(tutor__in=tutors).exists())
        self.assertTrue(
            TutorQualification.objects.filter(tutor__in=tutors).exists()
        )
        self.assertTrue(AvailabilitySlot.objects.filter(tutor__in=tutors).exists())
        self.assertEqual(
            StudentProfile.objects.filter(user__in=demo_users).count(),
            SAMPLE_COUNT,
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
            "Sample data can only be generated when DEBUG=True.",
        ):
            call_command("bake", verbosity=0)

        self.assertFalse(
            get_user_model()
            .objects.filter(email__startswith="bake-")
            .exists()
        )

    @override_settings(DEBUG=True)
    def test_user_counts_are_configured_by_module_constant(self):
        call_command("bake", verbosity=0)

        self.assertEqual(
            get_user_model()
            .objects.filter(email__startswith="bake-", role="STUDENT")
            .count(),
            SAMPLE_COUNT,
        )
