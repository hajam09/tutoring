import random
from datetime import date
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from accounts.models import ParentLink, StudentProfile
from tutors.models import (
    AvailabilityPeriod,
    AvailabilitySlot,
    Education,
    Favourite,
    Subject,
    SubjectOffered,
    TeachingLevel,
    TutorProfile,
    TutorQualification,
)


FIRST_NAMES = (
    "Aisha",
    "Amelia",
    "Amir",
    "Ben",
    "Charlotte",
    "Ethan",
    "Fatima",
    "Hannah",
    "Hassan",
    "Imogen",
    "Jack",
    "Laila",
    "Maya",
    "Oliver",
    "Priya",
    "Ravi",
    "Sofia",
    "Theo",
    "Yusuf",
    "Zara",
)
LAST_NAMES = (
    "Ahmed",
    "Ali",
    "Brown",
    "Clarke",
    "Davies",
    "Evans",
    "Hussain",
    "Khan",
    "Patel",
    "Robinson",
    "Smith",
    "Wilson",
)
TOWNS = (
    "Birmingham",
    "Bristol",
    "Cardiff",
    "Edinburgh",
    "Leeds",
    "Leicester",
    "London",
    "Manchester",
    "Nottingham",
    "Oxford",
)
SUBJECT_NAMES = ("Mathematics", "English", "Science", "History")
TUTOR_LEVELS = (
    TeachingLevel.KS2,
    TeachingLevel.KS3,
    TeachingLevel.GCSE,
    TeachingLevel.A_LEVEL,
)
EDUCATION_DETAILS = (
    ("University of Leeds", "BSc Mathematics"),
    ("University of Manchester", "BA English"),
    ("University of Bristol", "BSc Physics"),
    ("University of Birmingham", "BA History"),
)


class Command(BaseCommand):
    help = "Create realistic local tutor, student and parent demo data."
    default_number_of_users = 100
    default_password = "Tutoring-demo-123!"
    default_seed = 42
    maximum_number_of_users = 1000

    def add_arguments(self, parser):
        parser.add_argument(
            "--users",
            type=int,
            default=self.default_number_of_users,
            help="Total demo accounts to create (minimum 3).",
        )
        parser.add_argument(
            "--password",
            default=self.default_password,
            help="Password assigned to generated accounts.",
        )
        parser.add_argument(
            "--seed",
            type=int,
            default=self.default_seed,
            help="Random seed for repeatable demo data.",
        )

    def handle(self, *args, **options):
        if not settings.DEBUG:
            raise CommandError(
                "Demo data can only be generated when DEBUG=True."
            )

        number_of_users = options["users"]
        password = options["password"]
        if not 3 <= number_of_users <= self.maximum_number_of_users:
            raise CommandError(
                f"--users must be between 3 and {self.maximum_number_of_users}."
            )
        if not password:
            raise CommandError("--password cannot be empty.")

        random.seed(options["seed"])
        now = timezone.now()
        number_of_tutors = max(1, number_of_users // 5)
        number_of_parents = max(1, number_of_users // 4)
        number_of_students = number_of_users - number_of_tutors - number_of_parents
        minor_count = max(1, number_of_students // 3)
        self.created_count = 0
        self.reused_count = 0
        user_model = get_user_model()

        with transaction.atomic():
            self.subjects = self.get_subjects()
            tutors = self.seed_users(
                role=user_model.Role.TUTOR,
                number=number_of_tutors,
                password=password,
                now=now,
            )
            parents = self.seed_users(
                role=user_model.Role.PARENT,
                number=number_of_parents,
                password=password,
                now=now,
            )
            students = self.seed_users(
                role=user_model.Role.STUDENT,
                number=number_of_students,
                password=password,
                now=now,
            )
            self.seed_tutor_profiles(tutors)
            self.seed_students(students, parents, minor_count, now)
            self.seed_favourites(students, tutors)

        self.stdout.write(
            self.style.SUCCESS(
                f"Demo data ready: {number_of_tutors} tutors, "
                f"{number_of_students} students and {number_of_parents} parents "
                f"({self.created_count} accounts created, "
                f"{self.reused_count} existing accounts reused)."
            )
        )
        self.stdout.write(f"Password for generated accounts: {password}")

    def get_subjects(self):
        subjects = []
        for name in SUBJECT_NAMES:
            subject, _ = Subject.objects.get_or_create(
                name=name,
                defaults={"active": True},
            )
            if subject.active:
                subjects.append(subject)
        if not subjects:
            raise CommandError(
                "No active subjects are available for tutor demo profiles."
            )
        return subjects

    def seed_users(self, *, role, number, password, now):
        user_model = get_user_model()
        users = []
        role_prefix = role.lower()
        for index in range(1, number + 1):
            email = f"demo-{role_prefix}-{index:03d}@example.invalid"
            first_name = random.choice(FIRST_NAMES)
            last_name = random.choice(LAST_NAMES)
            user = user_model.objects.filter(email=email).first()
            if user is None:
                user = user_model.objects.create_user(
                    email=email,
                    role=role,
                    password=password,
                    first_name=first_name,
                    last_name=last_name,
                    email_verified_at=now,
                )
                self.created_count += 1
            else:
                if user.is_staff or user.is_superuser or user.role != role:
                    raise CommandError(
                        f"Refusing to change the existing account {email}."
                    )
                self.reused_count += 1
            users.append(user)
        return users

    def seed_tutor_profiles(self, tutors):
        levels = tuple(TUTOR_LEVELS)
        periods = tuple(AvailabilityPeriod)
        today = timezone.localdate()
        for index, user in enumerate(tutors):
            subject = self.subjects[index % len(self.subjects)]
            level = levels[index % len(levels)]
            town = TOWNS[index % len(TOWNS)]
            summary = (
                f"Friendly {subject.name.lower()} tutor supporting confident "
                "and steady progress."
            )
            about = (
                f"I help learners understand {subject.name.lower()} through "
                "clear explanations, practice and encouragement."
            )
            tutor, _ = TutorProfile.objects.get_or_create(user=user)
            if not tutor.summary and not tutor.about:
                tutor.summary = summary
                tutor.about = about
                tutor.teaches_online = True
                tutor.teaches_in_person = bool(index % 2)
                tutor.town = town
                tutor.is_published = True
                tutor.confirmed_adult_at = timezone.now()
                tutor.save()
            price = Decimal(random.choice(("25.00", "30.00", "35.00", "40.00")))
            SubjectOffered.objects.get_or_create(
                tutor=tutor,
                subject=subject,
                level=level,
                defaults={"price_per_hour": price},
            )

            school_name, qualification = EDUCATION_DETAILS[
                index % len(EDUCATION_DETAILS)
            ]
            start_year = today.year - random.randint(8, 18)
            start_date = date(start_year, 9, 1)
            end_date = date(start_year + random.randint(3, 5), 6, 30)
            if end_date > today:
                end_date = None
            Education.objects.get_or_create(
                tutor=tutor,
                school_name=school_name,
                qualification=qualification,
                start_date=start_date,
                defaults={"end_date": end_date},
            )
            TutorQualification.objects.get_or_create(
                tutor=tutor,
                subject=subject,
                level=TutorQualification.Level.A_LEVEL,
                defaults={"grade": random.choice(("A", "A*", "B"))},
            )

            availability = set(
                random.sample(range(7), k=random.randint(2, 5))
            )
            for day in availability:
                period = random.choice(periods)
                AvailabilitySlot.objects.get_or_create(
                    tutor=tutor,
                    day=day,
                    period=period,
                )

    def seed_students(self, students, parents, minor_count, now):
        today = timezone.localdate()
        for index, student in enumerate(students):
            if index < minor_count:
                age = random.randint(13, 17)
            else:
                age = random.randint(18, 55)
            try:
                date_of_birth = today.replace(year=today.year - age)
            except ValueError:
                date_of_birth = date(today.year - age, 2, 28)

            profile, _ = StudentProfile.objects.get_or_create(user=student)
            if profile.date_of_birth is None:
                profile.date_of_birth = date_of_birth
                profile.save(update_fields=("date_of_birth", "updated_at"))
            if profile.is_minor:
                self.ensure_parent_link(
                    student=student,
                    parent=parents[index % len(parents)],
                    now=now,
                )

    @staticmethod
    def ensure_parent_link(*, student, parent, now):
        if ParentLink.objects.filter(student=student).exists():
            return
        ParentLink.objects.create(
            student=student,
            parent=parent,
            status=ParentLink.Status.APPROVED,
            decided_at=now,
        )

    def seed_favourites(self, students, tutors):
        for student in students:
            count = random.randint(1, min(3, len(tutors)))
            for tutor in random.sample(tutors, k=count):
                Favourite.objects.get_or_create(
                    user=student,
                    tutor=tutor.tutor_profile,
                )
