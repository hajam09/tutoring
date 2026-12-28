import random
from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal
from itertools import islice

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count
from django.utils import timezone
from faker import Faker

from accounts.models import (
    ParentLink,
    ParentProfile,
    StudentProfile,
    generate_parent_link_code,
)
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
    validate_public_tutor_text,
)


class Command(BaseCommand):
    help = "Create realistic, configurable local demo data in batches."
    default_number_of_users = 100
    default_password = "Tutoring-demo-123!"
    default_seed = 42
    default_batch_size = 1000
    maximum_number_of_users = 100_000
    maximum_records = 1_000_000

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.education_per_tutor = 1
        self.qualifications_per_tutor = 1
        self.subject_offers_per_tutor = 1
        self.availability_slots_per_tutor = 3
        self.favourites_per_student = 1
        self.parent_links_per_minor = 1
        self.minor_student_ratio = 0.33
        self.batch_size = self.default_batch_size
        self.fake = Faker("en_GB")
        self.random = random.Random()
        self._student_birth_dates = None

    def add_arguments(self, parser):
        parser.add_argument(
            "--users",
            type=int,
            default=self.default_number_of_users,
            help="Total accounts to create, split across the three user roles.",
        )
        parser.add_argument(
            "--tutors",
            type=int,
            help="Exact tutor count; use role counts to control all account totals.",
        )
        parser.add_argument("--students", type=int, help="Exact student count.")
        parser.add_argument("--parents", type=int, help="Exact parent count.")
        parser.add_argument(
            "--education-per-tutor",
            type=int,
            default=self.education_per_tutor,
        )
        parser.add_argument(
            "--qualifications-per-tutor",
            type=int,
            default=self.qualifications_per_tutor,
        )
        parser.add_argument(
            "--subject-offers-per-tutor",
            type=int,
            default=self.subject_offers_per_tutor,
        )
        parser.add_argument(
            "--availability-slots-per-tutor",
            type=int,
            default=self.availability_slots_per_tutor,
        )
        parser.add_argument(
            "--favourites-per-student",
            type=int,
            default=self.favourites_per_student,
        )
        parser.add_argument(
            "--parent-links-per-minor",
            type=int,
            choices=(0, 1),
            default=self.parent_links_per_minor,
            help="At most one active parent link is allowed per student.",
        )
        parser.add_argument(
            "--minor-student-ratio",
            type=float,
            default=self.minor_student_ratio,
            help="Fraction of students aged 13–17, from 0 to 1.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=self.batch_size,
            help="Maximum number of rows inserted in one database batch.",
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
            help="Seed for repeatable names, profile data and record selection.",
        )

    def handle(self, *args, **options):
        if not settings.DEBUG:
            raise CommandError("Demo data can only be generated when DEBUG=True.")

        self._load_options(options)
        self.fake.seed_instance(self.seed)
        self.random.seed(self.seed)
        user_model = get_user_model()
        tutor_count, student_count, parent_count = self._role_counts(options)
        self._has_parents = parent_count > 0
        self.subjects = list(Subject.objects.filter(active=True).order_by("pk"))
        if not self.subjects:
            raise CommandError(
                "Add at least one active subject before generating demo tutors."
            )
        self._validate_counts(tutor_count, student_count, parent_count)

        self.created_count = 0
        self.reused_count = 0
        with transaction.atomic():
            tutors = self.seed_users(
                role=user_model.Role.TUTOR,
                number=tutor_count,
            )
            parents = self.seed_users(
                role=user_model.Role.PARENT,
                number=parent_count,
            )
            students = self.seed_users(
                role=user_model.Role.STUDENT,
                number=student_count,
            )
            self.ensure_role_profiles(tutors, parents, students)
            self.seed_tutor_profiles(tutors)
            self.seed_students(students, parents)
            self.seed_favourites(students, tutors)

        self.stdout.write(
            self.style.SUCCESS(
                f"Demo data ready: {tutor_count} tutors, {student_count} students "
                f"and {parent_count} parents "
                f"({self.created_count} accounts created, "
                f"{self.reused_count} existing accounts reused)."
            )
        )
        self.stdout.write(
            "Per-user targets: "
            f"education={self.education_per_tutor}, "
            f"qualifications={self.qualifications_per_tutor}, "
            f"subject offers={self.subject_offers_per_tutor}, "
            f"availability slots={self.availability_slots_per_tutor}, "
            f"favourites={self.favourites_per_student}, "
            f"parent links per minor={self.parent_links_per_minor}."
        )
        self.stdout.write(f"Password for generated accounts: {self.password}")

    def _load_options(self, options):
        self.seed = options["seed"]
        self.password = options["password"]
        self.batch_size = options["batch_size"]
        self.education_per_tutor = options["education_per_tutor"]
        self.qualifications_per_tutor = options["qualifications_per_tutor"]
        self.subject_offers_per_tutor = options["subject_offers_per_tutor"]
        self.availability_slots_per_tutor = options["availability_slots_per_tutor"]
        self.favourites_per_student = options["favourites_per_student"]
        self.parent_links_per_minor = options["parent_links_per_minor"]
        self.minor_student_ratio = options["minor_student_ratio"]

    @staticmethod
    def _role_counts(options):
        role_options = ("tutors", "students", "parents")
        if any(options[name] is not None for name in role_options):
            return tuple(options[name] or 0 for name in role_options)

        total = options["users"]
        if total < 3:
            raise CommandError("--users must be at least 3.")
        tutors = max(1, total // 5)
        parents = max(1, total // 4)
        students = total - tutors - parents
        return tutors, students, parents

    def _validate_counts(self, tutor_count, student_count, parent_count):
        counts = {
            "tutors": tutor_count,
            "students": student_count,
            "parents": parent_count,
            "education per tutor": self.education_per_tutor,
            "qualifications per tutor": self.qualifications_per_tutor,
            "subject offers per tutor": self.subject_offers_per_tutor,
            "availability slots per tutor": self.availability_slots_per_tutor,
            "favourites per student": self.favourites_per_student,
            "batch size": self.batch_size,
        }
        for label, count in counts.items():
            if count < 0:
                raise CommandError(f"{label.capitalize()} cannot be negative.")
        if tutor_count + student_count + parent_count > self.maximum_number_of_users:
            raise CommandError(
                f"Total accounts cannot exceed {self.maximum_number_of_users}."
            )
        if not self.batch_size:
            raise CommandError("--batch-size must be greater than zero.")
        if not 0 <= self.minor_student_ratio <= 1:
            raise CommandError("--minor-student-ratio must be between 0 and 1.")
        if self.availability_slots_per_tutor > 21:
            raise CommandError("A tutor can have at most 21 availability slots.")
        if self.parent_links_per_minor not in (0, 1):
            raise CommandError("A student can have at most one active parent link.")
        if self.favourites_per_student > tutor_count:
            raise CommandError(
                "--favourites-per-student cannot exceed the number of tutors."
            )
        max_offers = len(self.subjects) * len(TeachingLevel.choices)
        if self.subject_offers_per_tutor > max_offers:
            raise CommandError(
                "Subject offers per tutor exceed active subject/level combinations "
                f"({max_offers})."
            )
        estimated_records = (
            tutor_count
            + student_count
            + parent_count
            + tutor_count
            + student_count
            + parent_count
            + tutor_count
            * (
                self.education_per_tutor
                + self.qualifications_per_tutor
                + self.subject_offers_per_tutor
                + self.availability_slots_per_tutor
            )
            + student_count
            * (
                self.favourites_per_student
                + self.parent_links_per_minor
            )
        )
        if estimated_records > self.maximum_records:
            raise CommandError(
                f"Requested dataset exceeds the {self.maximum_records:,} row "
                "safety limit. Reduce counts or generate it in multiple runs."
            )
        if not self.password:
            raise CommandError("--password cannot be empty.")

    def seed_users(self, *, role, number):
        user_model = get_user_model()
        role_key = role.lower()
        user_data = []
        emails = []
        for index in range(1, number + 1):
            username = self.fake.user_name()
            email = f"{username}+{self.seed}-{role_key}-{index}@example.test".lower()
            emails.append(email)
            created_at = self.fake.date_time_between(
                start_date="-3y",
                end_date="-30d",
                tzinfo=timezone.get_current_timezone(),
            )
            user_data.append(
                {
                    "email": email,
                    "first_name": self.fake.first_name(),
                    "last_name": self.fake.last_name(),
                    "created_at": created_at,
                    "email_verified_at": self.fake.date_time_between(
                        start_date=created_at,
                        end_date="-1h",
                        tzinfo=timezone.get_current_timezone(),
                    ),
                }
            )

        existing_by_email = {}
        for email_batch in self._chunks(emails):
            existing_by_email.update(
                (user.email, user)
                for user in user_model.objects.filter(email__in=email_batch)
            )

        users = []
        new_users = []
        for data in user_data:
            existing = existing_by_email.get(data["email"])
            if existing is not None:
                if (
                    existing.is_staff
                    or existing.is_superuser
                    or existing.role != role
                ):
                    raise CommandError(
                        f"Refusing to reuse the existing account {existing.email}."
                    )
                users.append(existing)
                self.reused_count += 1
                continue

            user = user_model(
                email=data["email"],
                role=role,
                first_name=data["first_name"],
                last_name=data["last_name"],
                email_verified_at=data["email_verified_at"],
                created_at=data["created_at"],
            )
            user.set_password(self.password)
            users.append(user)
            new_users.append(user)

        self._bulk_create(user_model, new_users)
        self.created_count += len(new_users)
        created_at_by_email = {
            data["email"]: data["created_at"]
            for data in user_data
        }
        for user_batch in self._chunks(new_users):
            for user in user_batch:
                user.created_at = created_at_by_email[user.email]
            user_model.objects.bulk_update(
                user_batch,
                ("created_at", "email_verified_at"),
                batch_size=self.batch_size,
            )
        return users

    def ensure_role_profiles(self, tutors, parents, students):
        for users, profile_model, values_for_user in (
            (tutors, TutorProfile, None),
            (parents, ParentProfile, None),
            (
                students,
                StudentProfile,
                self.student_birth_dates(students),
            ),
        ):
            existing_ids = set()
            for user_batch in self._chunks(users):
                existing_ids.update(
                    profile_model.objects.filter(
                        user_id__in=[user.pk for user in user_batch]
                    ).values_list("user_id", flat=True)
                )
            missing = []
            for user in users:
                if user.pk in existing_ids:
                    continue
                if profile_model is ParentProfile:
                    missing.append(
                        ParentProfile(
                            user=user,
                            link_code=generate_parent_link_code(),
                        )
                    )
                elif profile_model is StudentProfile:
                    missing.append(
                        StudentProfile(
                            user=user,
                            date_of_birth=values_for_user[user.pk],
                        )
                    )
                else:
                    missing.append(TutorProfile(user=user))
            self._bulk_create(profile_model, missing)

    def student_birth_dates(self, students):
        if self._student_birth_dates is not None:
            return self._student_birth_dates
        minor_count = 0
        if students and self.minor_student_ratio and self._has_parents:
            minor_count = max(
                1,
                int(len(students) * self.minor_student_ratio),
            )
        if not self._has_parents:
            minor_count = 0
        dates = {}
        for index, student in enumerate(students):
            age = (
                self.random.randint(13, 17)
                if index < minor_count
                else self.random.randint(18, 55)
            )
            dates[student.pk] = self.fake.date_of_birth(
                minimum_age=age,
                maximum_age=age,
            )
        self._student_birth_dates = dates
        return dates

    def seed_tutor_profiles(self, tutors):
        profiles = self._profile_map(TutorProfile, tutors)
        levels = list(TeachingLevel.values)
        subject_levels = [
            (subject, level)
            for subject in self.subjects
            for level in levels
        ]
        existing_offers = defaultdict(set)
        for offer in self._objects_for_users(
            SubjectOffered,
            "tutor__user_id",
            tutors,
        ):
            existing_offers[offer.tutor_id].add((offer.subject_id, offer.level))

        offers = []
        profiles_to_update = []
        for user in tutors:
            profile = profiles[user.pk]
            subject = self.random.choice(self.subjects)
            if not profile.summary:
                profile.summary = self.fake.catch_phrase()[:256]
            if not profile.about:
                profile.about = self._safe_about(subject.name)
            profile.teaches_online = True
            profile.teaches_in_person = self.random.choice((True, False))
            profile.town = self.fake.city() if profile.teaches_in_person else ""
            profile.confirmed_adult_at = profile.confirmed_adult_at or user.created_at
            profile.is_published = profile.is_published or bool(
                self.subject_offers_per_tutor
                or existing_offers.get(profile.pk)
            )
            profiles_to_update.append(profile)

            available_pairs = [
                pair
                for pair in subject_levels
                if (pair[0].pk, pair[1]) not in existing_offers[profile.pk]
            ]
            needed_offers = max(
                0,
                self.subject_offers_per_tutor
                - len(existing_offers[profile.pk]),
            )
            for offered_subject, level in self.random.sample(
                available_pairs,
                k=min(needed_offers, len(available_pairs)),
            ):
                offers.append(
                    SubjectOffered(
                        tutor=profile,
                        subject=offered_subject,
                        level=level,
                        price_per_hour=Decimal(
                            self.random.randrange(1800, 6501, 100)
                        )
                        / Decimal("100"),
                    )
                )
        self._bulk_update(
            TutorProfile,
            profiles_to_update,
            (
                "summary",
                "about",
                "teaches_online",
                "teaches_in_person",
                "town",
                "confirmed_adult_at",
                "is_published",
            ),
        )
        self._bulk_create(SubjectOffered, offers)

        existing_counts = self._counts_by_tutor(Education, tutors)
        education_rows = []
        today = timezone.localdate()
        for user in tutors:
            profile = profiles[user.pk]
            missing_count = max(
                0,
                self.education_per_tutor - existing_counts[profile.pk],
            )
            for _ in range(missing_count):
                subject = self.random.choice(self.subjects)
                start_date = self.fake.date_between(
                    start_date="-20y",
                    end_date="-5y",
                )
                end_date = min(
                    start_date + timedelta(days=self.random.randint(3, 5) * 365),
                    today,
                )
                education_rows.append(
                    Education(
                        tutor=profile,
                        school_name=f"{self.fake.city()} University",
                        qualification=(
                            f"{self.random.choice(('BA', 'BSc', 'MA', 'MSc', 'BEng'))} "
                            f"{subject.name}"
                        ),
                        start_date=start_date,
                        end_date=end_date,
                    )
                )
        self._bulk_create(Education, education_rows)

        existing_counts = self._counts_by_tutor(TutorQualification, tutors)
        qualification_rows = []
        qualification_levels = list(TutorQualification.Level.values)
        for user in tutors:
            profile = profiles[user.pk]
            missing_count = max(
                0,
                self.qualifications_per_tutor - existing_counts[profile.pk],
            )
            for _ in range(missing_count):
                qualification_rows.append(
                    TutorQualification(
                        tutor=profile,
                        subject=self.random.choice(self.subjects),
                        level=self.random.choice(qualification_levels),
                        grade=self.random.choice(("A*", "A", "B", "Merit", "")),
                    )
                )
        self._bulk_create(TutorQualification, qualification_rows)

        existing_slots = defaultdict(set)
        for slot in self._objects_for_users(
            AvailabilitySlot,
            "tutor__user_id",
            tutors,
        ):
            existing_slots[slot.tutor_id].add((slot.day, slot.period))
        slot_pairs = [
            (day, period)
            for day, _ in AvailabilitySlot.Day.choices
            for period in AvailabilityPeriod.values
        ]
        availability_rows = []
        for user in tutors:
            profile = profiles[user.pk]
            missing_count = max(
                0,
                self.availability_slots_per_tutor
                - len(existing_slots[profile.pk]),
            )
            available_pairs = [
                pair
                for pair in slot_pairs
                if pair not in existing_slots[profile.pk]
            ]
            availability_rows.extend(
                AvailabilitySlot(tutor=profile, day=day, period=period)
                for day, period in self.random.sample(
                    available_pairs,
                    k=min(missing_count, len(available_pairs)),
                )
            )
        self._bulk_create(AvailabilitySlot, availability_rows)

    def seed_students(self, students, parents):
        profiles = self._profile_map(StudentProfile, students)
        birth_dates = self.student_birth_dates(students)
        missing_birth_dates = []
        for student in students:
            profile = profiles[student.pk]
            if profile.date_of_birth is None:
                profile.date_of_birth = birth_dates[student.pk]
                missing_birth_dates.append(profile)
        self._bulk_update(
            StudentProfile,
            missing_birth_dates,
            ("date_of_birth",),
        )

        if self.parent_links_per_minor and parents:
            links = []
            for student_batch in self._chunks(students):
                existing_students = set(
                    ParentLink.objects.filter(
                        student_id__in=[student.pk for student in student_batch],
                        status__in=(
                            ParentLink.Status.PENDING,
                            ParentLink.Status.APPROVED,
                        ),
                    ).values_list("student_id", flat=True)
                )
                for student in student_batch:
                    profile = profiles[student.pk]
                    if not profile.is_minor or student.pk in existing_students:
                        continue
                    decided_at = self.fake.date_time_between(
                        start_date="-1y",
                        end_date="-2d",
                        tzinfo=timezone.get_current_timezone(),
                    )
                    parent = self.random.choice(parents)
                    requested_at = decided_at - timedelta(
                        days=self.random.randint(1, 30)
                    )
                    links.append(
                        ParentLink(
                            student=student,
                            parent=parent,
                            status=ParentLink.Status.APPROVED,
                            requested_at=requested_at,
                            decided_at=decided_at,
                            consent_given_at=decided_at,
                            consent_given_by=parent,
                        )
                    )
            self._bulk_create(ParentLink, links)
            self._bulk_update(
                ParentLink,
                links,
                ("requested_at", "decided_at", "consent_given_at"),
            )

    def seed_favourites(self, students, tutors):
        if not students or not tutors or not self.favourites_per_student:
            return
        tutor_profiles = self._profile_map(TutorProfile, tutors)
        existing = defaultdict(set)
        for favourite in self._objects_for_users(
            Favourite,
            "user_id",
            students,
        ):
            existing[favourite.user_id].add(favourite.tutor_id)

        favourites = []
        for student in students:
            already_favoured = existing[student.pk]
            missing_count = max(
                0,
                self.favourites_per_student - len(already_favoured),
            )
            candidates = [
                tutor_profiles[tutor.pk]
                for tutor in tutors
                if tutor_profiles[tutor.pk].pk not in already_favoured
            ]
            favourites.extend(
                Favourite(user=student, tutor=tutor_profile)
                for tutor_profile in self.random.sample(
                    candidates,
                    k=min(missing_count, len(candidates)),
                )
            )
        self._bulk_create(Favourite, favourites)

    def _safe_about(self, subject_name):
        for _ in range(10):
            about = (
                f"I help learners build confidence in {subject_name} through "
                f"{self.fake.bs()} and clear explanations."
            )
            try:
                validate_public_tutor_text(about)
            except ValidationError:
                continue
            return about
        return f"Supportive tutoring in {subject_name}, shaped around each learner."

    def _profile_map(self, model, users):
        profiles = {}
        for user_batch in self._chunks(users):
            profiles.update(
                (profile.user_id, profile)
                for profile in model.objects.filter(
                    user_id__in=[user.pk for user in user_batch]
                )
            )
        return profiles

    def _objects_for_users(self, model, user_field, users):
        for user_batch in self._chunks(users):
            user_ids = [user.pk for user in user_batch]
            yield from model.objects.filter(
                **{f"{user_field}__in": user_ids}
            ).iterator(chunk_size=self.batch_size)

    def _counts_by_tutor(self, model, tutors):
        counts = Counter()
        for tutor_batch in self._chunks(tutors):
            tutor_ids = [tutor.pk for tutor in tutor_batch]
            for row in (
                model.objects.filter(tutor__user_id__in=tutor_ids)
                .values("tutor_id")
                .annotate(total=Count("pk"))
            ):
                counts[row["tutor_id"]] = row["total"]
        return counts

    def _bulk_create(self, model, objects):
        iterator = iter(objects)
        created = 0
        while batch := list(islice(iterator, self.batch_size)):
            model.objects.bulk_create(batch, batch_size=self.batch_size)
            created += len(batch)
        return created

    def _bulk_update(self, model, objects, fields):
        objects = list(objects)
        for batch in self._chunks(objects):
            model.objects.bulk_update(
                batch,
                fields,
                batch_size=self.batch_size,
            )

    def _chunks(self, values):
        iterator = iter(values)
        while batch := list(islice(iterator, self.batch_size)):
            yield batch
