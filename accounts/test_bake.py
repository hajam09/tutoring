from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import ParentLink, ParentProfile, StudentProfile
from tutors.models import (
    AvailabilitySlot,
    Education,
    Favourite,
    SubjectOffered,
    TutorProfile,
    TutorQualification,
)


User = get_user_model()


@override_settings(DEBUG=True)
class BakeCommandTests(TestCase):
    def test_creates_repeatable_faker_data_to_per_user_targets_in_batches(self):
        options = {
            "tutors": 2,
            "students": 3,
            "parents": 1,
            "education_per_tutor": 2,
            "qualifications_per_tutor": 2,
            "subject_offers_per_tutor": 2,
            "availability_slots_per_tutor": 3,
            "favourites_per_student": 1,
            "parent_links_per_minor": 1,
            "minor_student_ratio": 1,
            "batch_size": 2,
            "seed": 723,
            "password": "Tutoring-demo-123!",
            "stdout": StringIO(),
        }

        call_command("bake", **options)

        tutors = User.objects.filter(role=User.Role.TUTOR)
        students = User.objects.filter(role=User.Role.STUDENT)
        parents = User.objects.filter(role=User.Role.PARENT)
        self.assertEqual((tutors.count(), students.count(), parents.count()), (2, 3, 1))
        self.assertEqual(TutorProfile.objects.count(), 2)
        self.assertEqual(StudentProfile.objects.count(), 3)
        self.assertEqual(ParentProfile.objects.count(), 1)
        self.assertEqual(Education.objects.count(), 4)
        self.assertEqual(TutorQualification.objects.count(), 4)
        self.assertEqual(SubjectOffered.objects.count(), 4)
        self.assertEqual(AvailabilitySlot.objects.count(), 6)
        self.assertEqual(Favourite.objects.count(), 3)
        self.assertEqual(ParentLink.objects.count(), 3)
        self.assertTrue(all(user.first_name and user.last_name for user in tutors))
        self.assertTrue(all(user.email.endswith("@example.test") for user in students))
        self.assertTrue(all(
            user.created_at < timezone.now()
            and user.created_at <= user.email_verified_at < timezone.now()
            for user in User.objects.all()
        ))
        self.assertTrue(all(
            profile.date_of_birth < timezone.localdate()
            for profile in StudentProfile.objects.all()
        ))
        self.assertTrue(all(
            entry.start_date < timezone.localdate()
            and entry.end_date <= timezone.localdate()
            for entry in Education.objects.all()
        ))

        call_command("bake", **options)

        self.assertEqual(User.objects.count(), 6)
        self.assertEqual(Education.objects.count(), 4)
        self.assertEqual(TutorQualification.objects.count(), 4)
        self.assertEqual(SubjectOffered.objects.count(), 4)
        self.assertEqual(AvailabilitySlot.objects.count(), 6)
        self.assertEqual(Favourite.objects.count(), 3)
        self.assertEqual(ParentLink.objects.count(), 3)
