from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

User = get_user_model()


class Command(BaseCommand):
    help = 'Create realistic, configurable local sample data in batches.'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

    def _create_tutors(self):
        NUMBER_OF_TUTORS = 300


    def _create_parents(self):
        NUMBER_OF_PARENTS = 100

    def _create_students_below_18(self):
        NUMBER_OF_STUDENTS = 300

    def _create_students_above_18(self):
        NUMBER_OF_STUDENTS = 300

    def _create_lessons(self):
        import random
        from bookings.models import Lesson
        from tutors.models import TutorProfile

        NUMBER_OF_LESSONS = 2000

        tutors = TutorProfile.objects.all()
        students = User.objects.filter(student_profile__isnull=False)

        lst = []

        for index in range(NUMBER_OF_LESSONS):

            Lesson(
                tutor=random.choice(tutors),
                student=random.choice(students),
            )