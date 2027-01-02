from datetime import datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from faker import Faker

from accounts.models import (
    DataExportAudit,
    DeletionRequest,
    LegalAcceptance,
    ParentLink,
    ParentLinkLookupLimit,
    ParentProfile,
    StudentProfile,
    generate_parent_link_code,
)
from bookings.models import Lesson, RescheduleRequest
from community.models import (
    CommunityComment,
    ContactEnquiry,
    Conversation,
    Message,
    ModerationAuditEntry,
    Reaction,
    Report,
    Review,
    StaffConversationAccessAudit,
    SubmissionRateLimit,
    TutorQuestion,
)
from notifications.models import Notification
from payments.models import (
    PaymentEntry,
    PaymentReceipt,
    StripeCheckout,
    StripeWebhookEvent,
)
from tutors.models import (
    AvailabilityPeriod,
    AvailabilitySlot,
    BadgeType,
    Education,
    Favourite,
    Subject,
    SubjectOffered,
    TeachingFeature,
    TeachingLevel,
    TutorBadge,
    TutorBadgeAudit,
    TutorProfile,
    TutorQualification,
)

SAMPLE_COUNT = 5
SAMPLE_SEED = 42
SAMPLE_PASSWORD = "Tutoring-demo-123!"
USER = get_user_model()
UK_TIME_ZONE = ZoneInfo("Europe/London")


class Command(BaseCommand):
    help = "Create realistic, configurable local sample data in batches."

    default_number_of_users = SAMPLE_COUNT * 4
    default_number_of_admins = 1
    default_password = SAMPLE_PASSWORD
    default_seed = SAMPLE_SEED
    default_batch_size = 1000
    maximum_number_of_users = 100_000
    maximum_records = 1_000_000

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.tutors = SAMPLE_COUNT
        self.students = SAMPLE_COUNT * 2
        self.parents = SAMPLE_COUNT
        self.admins = self.default_number_of_admins
        self.education_per_tutor = 2
        self.qualifications_per_tutor = 2
        self.subject_offers_per_tutor = 3
        self.availability_slots_per_tutor = 4
        self.features_per_tutor = 2
        self.badges_per_tutor = 2
        self.favourites_per_student = 3
        self.parent_links_per_minor = 1
        self.minor_student_ratio = 0.35
        self.lessons_per_student = 1
        self.lesson_requests_per_tutor = 1
        self.reschedules_per_lesson = 1
        self.conversations_per_student = 1
        self.messages_per_conversation = 2
        self.questions_per_tutor = 2
        self.reviews_per_tutor = 2
        self.comments_per_content = 1
        self.reactions_per_content = 2
        self.reports_per_tutor = 1
        self.notifications_per_user = 2
        self.contact_enquiries = SAMPLE_COUNT
        self.subject_count = 20
        self.features_count = 8
        self.badge_types_count = 5
        self.batch_size = self.default_batch_size
        self.seed = self.default_seed
        self.password = self.default_password
        self.faker = Faker("en_GB")

    def add_arguments(self, parser):
        parser.add_argument(
            "--users",
            type=int,
            default=self.default_number_of_users,
            help="Total tutor, student and parent accounts, split across roles.",
        )
        for role in ("tutors", "students", "parents"):
            parser.add_argument(
                f"--{role}",
                type=int,
                default=None,
                help=f"Exact number of {role}. Set all role counts to control the split.",
            )
        parser.add_argument("--admins", type=int, default=self.admins)
        for option, attribute in (
            ("education-per-tutor", "education_per_tutor"),
            ("qualifications-per-tutor", "qualifications_per_tutor"),
            ("subject-offers-per-tutor", "subject_offers_per_tutor"),
            ("availability-slots-per-tutor", "availability_slots_per_tutor"),
            ("features-per-tutor", "features_per_tutor"),
            ("badges-per-tutor", "badges_per_tutor"),
            ("favourites-per-student", "favourites_per_student"),
            ("parent-links-per-minor", "parent_links_per_minor"),
            ("lessons-per-student", "lessons_per_student"),
            ("lesson-requests-per-tutor", "lesson_requests_per_tutor"),
            ("reschedules-per-lesson", "reschedules_per_lesson"),
            ("conversations-per-student", "conversations_per_student"),
            ("messages-per-conversation", "messages_per_conversation"),
            ("questions-per-tutor", "questions_per_tutor"),
            ("reviews-per-tutor", "reviews_per_tutor"),
            ("comments-per-content", "comments_per_content"),
            ("reactions-per-content", "reactions_per_content"),
            ("reports-per-tutor", "reports_per_tutor"),
            ("notifications-per-user", "notifications_per_user"),
            ("contact-enquiries", "contact_enquiries"),
            ("subjects", "subject_count"),
            ("teaching-features", "features_count"),
            ("badge-types", "badge_types_count"),
        ):
            parser.add_argument(
                f"--{option}",
                type=int,
                default=getattr(self, attribute),
            )
        parser.add_argument(
            "--minor-student-ratio",
            type=float,
            default=self.minor_student_ratio,
            help="Share of student accounts aged 13–17, from 0 to 1.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=self.batch_size,
            help="Maximum records per bulk database operation.",
        )
        parser.add_argument(
            "--password",
            default=self.password,
            help="Password assigned to generated accounts.",
        )
        parser.add_argument(
            "--seed",
            type=int,
            default=self.seed,
            help="Seed for repeatable names, profile data and choices.",
        )

    def handle(self, *args, **options):
        if not settings.DEBUG:
            raise CommandError("Demo data can only be generated when DEBUG=True.")

        self._load_options(options)
        self._validate_options()
        self.now = timezone.now()
        self.today = timezone.localdate(self.now)
        self.created_count = 0
        self.faker = Faker("en_GB")
        self.faker.seed_instance(self.seed)

        with transaction.atomic():
            self.subjects = self._create_subjects()
            self.features = self._create_teaching_features()
            self.badge_types = self._create_badge_types()
            self.tutor_users = self._create_tutors()
            self.student_users = self._create_students()
            self.parent_users = self._create_parents()
            self.admin_users = self._create_admins()
            self.tutors = self._create_tutor_profiles()
            self.student_profiles = self._create_student_profiles()
            self.parent_profiles = self._create_parent_profiles()
            self.students = self.student_users
            self.parents = self.parent_users
            self._create_tutor_features()
            self._create_tutor_education()
            self._create_tutor_qualifications()
            self._create_subject_offers()
            self._create_availability_slots()
            self._create_tutor_badges()
            self._create_favourites()
            self._create_parent_links()
            self._create_account_records()
            self.lessons = self._create_lessons()
            self.lesson_requests = self._create_lesson_requests()
            self._create_reschedule_requests()
            self._create_payment_records()
            self._create_community_records()
            self._create_notifications()

        self.stdout.write(
            self.style.SUCCESS(
                f"Demo data ready: {self.created_count:,} records created "
                f"({len(self.tutor_users)} tutors, {len(self.student_users)} "
                f"students, {len(self.parent_users)} parents, "
                f"{len(self.admin_users)} staff accounts)."
            )
        )
        self.stdout.write(f"Password for generated accounts: {self.password}")

    def _load_options(self, options):
        role_options = (options["tutors"], options["students"], options["parents"])
        if any(value is not None for value in role_options):
            self.tutors, self.students, self.parents = tuple(
                value or 0 for value in role_options
            )
        else:
            total = options["users"]
            self.tutors = total // 4
            self.parents = total // 4
            self.students = total - self.tutors - self.parents
        for option, attribute in (
            ("admins", "admins"),
            ("education_per_tutor", "education_per_tutor"),
            ("qualifications_per_tutor", "qualifications_per_tutor"),
            ("subject_offers_per_tutor", "subject_offers_per_tutor"),
            ("availability_slots_per_tutor", "availability_slots_per_tutor"),
            ("features_per_tutor", "features_per_tutor"),
            ("badges_per_tutor", "badges_per_tutor"),
            ("favourites_per_student", "favourites_per_student"),
            ("parent_links_per_minor", "parent_links_per_minor"),
            ("lessons_per_student", "lessons_per_student"),
            ("lesson_requests_per_tutor", "lesson_requests_per_tutor"),
            ("reschedules_per_lesson", "reschedules_per_lesson"),
            ("conversations_per_student", "conversations_per_student"),
            ("messages_per_conversation", "messages_per_conversation"),
            ("questions_per_tutor", "questions_per_tutor"),
            ("reviews_per_tutor", "reviews_per_tutor"),
            ("comments_per_content", "comments_per_content"),
            ("reactions_per_content", "reactions_per_content"),
            ("reports_per_tutor", "reports_per_tutor"),
            ("notifications_per_user", "notifications_per_user"),
            ("contact_enquiries", "contact_enquiries"),
            ("subjects", "subject_count"),
            ("teaching_features", "features_count"),
            ("badge_types", "badge_types_count"),
            ("batch_size", "batch_size"),
            ("seed", "seed"),
            ("password", "password"),
            ("minor_student_ratio", "minor_student_ratio"),
        ):
            setattr(self, attribute, options[option])

    def _validate_options(self):
        counts = {
            "tutors": self.tutors,
            "students": self.students,
            "parents": self.parents,
            "admins": self.admins,
            "education per tutor": self.education_per_tutor,
            "qualifications per tutor": self.qualifications_per_tutor,
            "subject offers per tutor": self.subject_offers_per_tutor,
            "availability slots per tutor": self.availability_slots_per_tutor,
            "features per tutor": self.features_per_tutor,
            "badges per tutor": self.badges_per_tutor,
            "favourites per student": self.favourites_per_student,
            "parent links per minor": self.parent_links_per_minor,
            "lessons per student": self.lessons_per_student,
            "lesson requests per tutor": self.lesson_requests_per_tutor,
            "reschedules per lesson": self.reschedules_per_lesson,
            "conversations per student": self.conversations_per_student,
            "messages per conversation": self.messages_per_conversation,
            "questions per tutor": self.questions_per_tutor,
            "reviews per tutor": self.reviews_per_tutor,
            "comments per content": self.comments_per_content,
            "reactions per content": self.reactions_per_content,
            "reports per tutor": self.reports_per_tutor,
            "notifications per user": self.notifications_per_user,
            "contact enquiries": self.contact_enquiries,
            "subjects": self.subject_count,
            "teaching features": self.features_count,
            "badge types": self.badge_types_count,
        }
        for label, count in counts.items():
            if count < 0:
                raise CommandError(f"{label.capitalize()} cannot be negative.")
        total_users = self.tutors + self.students + self.parents + self.admins
        if total_users > self.maximum_number_of_users:
            raise CommandError(
                f"Total accounts cannot exceed {self.maximum_number_of_users:,}."
            )
        if self.batch_size < 1:
            raise CommandError("--batch-size must be greater than zero.")
        if not self.password:
            raise CommandError("--password cannot be empty.")
        if not 0 <= self.minor_student_ratio <= 1:
            raise CommandError("--minor-student-ratio must be between 0 and 1.")
        if self.parent_links_per_minor not in (0, 1):
            raise CommandError("A minor can have at most one active parent link.")
        if self.availability_slots_per_tutor > 21:
            raise CommandError("A tutor can have at most 21 availability slots.")
        if self.lesson_requests_per_tutor > 12:
            raise CommandError("Lesson requests per tutor cannot exceed 12.")
        if self.favourites_per_student > self.tutors:
            raise CommandError(
                "Favourites per student cannot exceed the number of tutors."
            )
        if self.conversations_per_student > self.tutors:
            raise CommandError(
                "Conversations per student cannot exceed the number of tutors."
            )
        if self.reviews_per_tutor > self.students:
            raise CommandError(
                "Reviews per tutor cannot exceed the number of students."
            )
        if self.students and self.reactions_per_content > self.students - 1:
            raise CommandError(
                "Reactions per content cannot exceed the number of other students."
            )
        estimated_records = (
            total_users
            + self.subject_count
            + self.features_count
            + max(self.badge_types_count, self.badges_per_tutor, 5)
            + self.contact_enquiries * 2
            + self.tutors
            * (
                1
                + self.education_per_tutor
                + self.qualifications_per_tutor
                + self.subject_offers_per_tutor
                + self.availability_slots_per_tutor
                + self.features_per_tutor
                + self.badges_per_tutor * 2
                + self.lesson_requests_per_tutor
                + self.questions_per_tutor
                + self.reviews_per_tutor
                + self.reports_per_tutor
                + self.notifications_per_user
            )
            + self.students
            * (
                4
                + self.favourites_per_student
                + self.lessons_per_student * (5 + self.reschedules_per_lesson)
                + self.conversations_per_student
                * (2 + self.messages_per_conversation)
                + self.notifications_per_user
            )
            + self.parents * (1 + self.notifications_per_user)
            + self.admins * self.notifications_per_user
            + self.tutors
            * (self.questions_per_tutor + self.reviews_per_tutor)
            * (self.comments_per_content + self.reactions_per_content)
        )
        if estimated_records > self.maximum_records:
            raise CommandError(
                f"Requested data exceeds the {self.maximum_records:,}-record "
                "safety limit."
            )

    def _seed_faker(self, label):
        label_seed = sum((index + 1) * ord(char) for index, char in enumerate(label))
        self.faker.seed_instance(self.seed + label_seed)

    def _chunks(self, objects):
        for start in range(0, len(objects), self.batch_size):
            yield objects[start : start + self.batch_size]

    def _bulk_create(self, model, objects):
        objects = list(objects)
        for batch in self._chunks(objects):
            model.objects.bulk_create(batch, batch_size=self.batch_size)
        self.created_count += len(objects)
        return objects

    def _bulk_update(self, model, objects, fields):
        objects = list(objects)
        for batch in self._chunks(objects):
            model.objects.bulk_update(
                batch,
                fields,
                batch_size=self.batch_size,
            )

    def _create_missing(
        self,
        model,
        objects,
        key_fields,
        *,
        scope_field=None,
        scope_values=None,
    ):
        objects = list(objects)
        existing = set()
        if scope_field is None:
            existing.update(model.objects.values_list(*key_fields))
        else:
            scope_values = list(dict.fromkeys(scope_values or ()))
            for values in self._chunks(scope_values):
                existing.update(
                    model.objects.filter(
                        **{f"{scope_field}__in": values}
                    ).values_list(*key_fields)
                )
        missing = []
        for obj in objects:
            key = tuple(getattr(obj, field) for field in key_fields)
            if key not in existing:
                existing.add(key)
                missing.append(obj)
        self._bulk_create(model, missing)
        return missing

    def _role_email(self, role, index):
        self._seed_faker(f"user-{role}-{index}")
        first = self.faker.first_name()
        last = self.faker.last_name()
        local_name = "".join(
            character.lower()
            for character in f"{first}.{last}"
            if character.isalnum() or character == "."
        )
        return f"{local_name}.{self.seed}-{role.lower()}-{index}@example.test"

    def _create_users_for_role(self, role, count, *, is_admin=False):
        self._seed_faker(f"users-{role}")
        emails = [
            self._role_email(role, index)
            for index in range(1, count + 1)
        ]
        existing_by_email = {
            user.email: user
            for user in USER.objects.filter(email__in=emails)
        }
        users = []
        new_users = []
        joined_by_email = {}

        for index, email in enumerate(emails, start=1):
            existing = existing_by_email.get(email)
            if existing is not None:
                if (
                    existing.role != role
                    or existing.is_staff != is_admin
                    or existing.is_superuser != is_admin
                ):
                    raise CommandError(
                        f"Refusing to reuse the existing account {existing.email}."
                    )
                users.append(existing)
                continue

            self._seed_faker(f"user-{role}-{index}")
            first_name = self.faker.first_name()
            last_name = self.faker.last_name()
            joined_at = self.faker.date_time_between(
                start_date="-3y",
                end_date="-30d",
                tzinfo=timezone.get_current_timezone(),
            )
            verified_at = self.faker.date_time_between(
                start_date=joined_at,
                end_date="now",
                tzinfo=timezone.get_current_timezone(),
            )
            user = USER(
                email=email,
                role=role,
                first_name=first_name,
                last_name=last_name,
                date_joined=joined_at,
                created_at=joined_at,
                email_verified_at=verified_at,
                email_notifications_enabled=self.faker.boolean(
                    chance_of_getting_true=90,
                ),
                is_active=True,
                is_staff=is_admin,
                is_superuser=is_admin,
            )
            user.set_password(self.password)
            users.append(user)
            new_users.append(user)
            joined_by_email[email] = joined_at

        self._bulk_create(USER, new_users)
        if new_users:
            for user in new_users:
                user.created_at = joined_by_email[user.email]
            self._bulk_update(USER, new_users, ("created_at",))
        return users

    def _create_tutors(self):
        return self._create_users_for_role(USER.Role.TUTOR, self.tutors)

    def _create_students(self):
        return self._create_users_for_role(USER.Role.STUDENT, self.students)

    def _create_parents(self):
        return self._create_users_for_role(USER.Role.PARENT, self.parents)

    def _create_admins(self):
        return self._create_users_for_role(USER.Role.ADMIN, self.admins, is_admin=True)

    def _create_subjects(self):
        subjects = list(Subject.objects.filter(active=True).order_by("pk"))
        target = max(
            self.subject_count,
            self.subject_offers_per_tutor,
            1 if self.tutors else 0,
        )
        known_names = {subject.name.casefold() for subject in subjects}
        self._seed_faker("subjects")
        candidates = []
        index = 1
        while len(subjects) + len(candidates) < target:
            name = f"{self.faker.word().title()} Studies {self.seed}-{index}"
            index += 1
            if name.casefold() in known_names:
                continue
            known_names.add(name.casefold())
            candidates.append(Subject(name=name, active=True))
        self._bulk_create(Subject, candidates)
        return subjects + candidates

    def _create_teaching_features(self):
        features = list(TeachingFeature.objects.filter(active=True).order_by("pk"))
        target = max(self.features_count, self.features_per_tutor)
        known_names = {feature.name.casefold() for feature in features}
        self._seed_faker("teaching-features")
        candidates = []
        index = 1
        while len(features) + len(candidates) < target:
            name = f"{self.faker.catch_phrase()} {self.seed}-{index}"
            index += 1
            if name.casefold() in known_names:
                continue
            known_names.add(name.casefold())
            candidates.append(TeachingFeature(name=name, active=True))
        self._bulk_create(TeachingFeature, candidates)
        return features + candidates

    def _create_badge_types(self):
        default_types = (
            ("IDENTITY", "Identity", "Identity verification", "A verified identity."),
            (
                "ENHANCED_DBS",
                "Enhanced DBS",
                "Enhanced DBS check",
                "A current enhanced DBS certificate.",
            ),
            ("SC_CLEARANCE", "SC clearance", "Security clearance", "A current clearance."),
            (
                "QUALIFICATION",
                "Qualification",
                "Qualification verification",
                "Evidence of the qualification.",
            ),
            (
                "TRUSTED_BY_SCHOOL",
                "Trusted by a school",
                "School reference",
                "A school contact who can confirm this reference.",
            ),
        )
        existing = {item.code: item for item in BadgeType.objects.all()}
        candidates = []
        for code, name, description, guidance in default_types:
            if code not in existing:
                candidates.append(
                    BadgeType(
                        code=code,
                        name=name,
                        description=description,
                        evidence_guidance=guidance,
                        active=True,
                    )
                )
        self._bulk_create(BadgeType, candidates)
        existing = {item.code: item for item in BadgeType.objects.all()}

        self._seed_faker("additional-badge-types")
        target = max(
            self.badge_types_count,
            self.badges_per_tutor,
            len(default_types),
        )
        index = 1
        candidates = []
        while len(existing) < target:
            code = f"BAKE{self.seed}_{index}"
            index += 1
            if code in existing:
                continue
            badge_type = BadgeType(
                code=code,
                name=f"{self.faker.job()} verification",
                description="A sample tutor credential for local development.",
                evidence_guidance="Provide suitable supporting evidence.",
                active=True,
            )
            candidates.append(badge_type)
            existing[code] = badge_type
        self._bulk_create(BadgeType, candidates)
        return list(existing.values())

    def _create_tutor_profiles(self):
        existing = {
            profile.user_id: profile
            for profile in TutorProfile.objects.filter(
                user__in=self.tutor_users,
            )
        }
        candidates = []
        self._seed_faker("tutor-profiles")
        for index, user in enumerate(self.tutor_users):
            self._seed_faker(f"tutor-profile-{index}")
            subject = self.subjects[index % len(self.subjects)]
            teaches_online = self.faker.boolean(chance_of_getting_true=90)
            teaches_in_person = self.faker.boolean(chance_of_getting_true=55)
            if not teaches_online and not teaches_in_person:
                teaches_online = True
            candidates.append(
                TutorProfile(
                    user=user,
                    summary=(
                        f"Supportive {self.faker.job().lower()} tutor "
                        f"for {subject.name}"
                    )[:256],
                    about=(
                        f"I help learners build confidence in {subject.name} "
                        "with patient explanations, purposeful practice and "
                        "clear feedback."
                    ),
                    teaches_online=teaches_online,
                    teaches_in_person=teaches_in_person,
                    town=self.faker.city() if teaches_in_person else "",
                    is_published=True,
                    confirmed_adult_at=self.now - timedelta(days=30),
                )
            )
        self._create_missing(
            TutorProfile,
            candidates,
            ("user_id",),
            scope_field="user_id",
            scope_values=[user.pk for user in self.tutor_users],
        )
        return [
            existing.get(user.pk)
            or TutorProfile.objects.get(user=user)
            for user in self.tutor_users
        ]

    def _create_student_profiles(self):
        existing = {
            profile.user_id: profile
            for profile in StudentProfile.objects.filter(
                user__in=self.student_users,
            )
        }
        self._seed_faker("student-profiles")
        candidates = []
        for index, user in enumerate(self.student_users):
            is_minor = (
                bool(self.parent_users)
                and self.faker.boolean(
                    chance_of_getting_true=round(self.minor_student_ratio * 100),
                )
            )
            age = (
                self.faker.random_int(min=13, max=17)
                if is_minor
                else self.faker.random_int(min=18, max=65)
            )
            date_of_birth = self.faker.date_of_birth(
                minimum_age=age,
                maximum_age=age,
            )
            candidates.append(
                StudentProfile(user=user, date_of_birth=date_of_birth)
            )
        self._create_missing(
            StudentProfile,
            candidates,
            ("user_id",),
            scope_field="user_id",
            scope_values=[user.pk for user in self.student_users],
        )
        profiles = [
            existing.get(user.pk)
            or StudentProfile.objects.get(user=user)
            for user in self.student_users
        ]
        self.minor_students = [
            user for user, profile in zip(self.student_users, profiles)
            if profile.is_minor and profile.date_of_birth is not None
        ]
        for user, profile in zip(self.student_users, profiles):
            user.student_profile = profile
        return profiles

    def _create_parent_profiles(self):
        existing_user_ids = set(
            ParentProfile.objects.filter(user__in=self.parent_users)
            .values_list("user_id", flat=True)
        )
        candidates = [
            ParentProfile(user=user, link_code=generate_parent_link_code())
            for user in self.parent_users
            if user.pk not in existing_user_ids
        ]
        self._bulk_create(ParentProfile, candidates)
        return list(
            ParentProfile.objects.filter(user__in=self.parent_users).order_by("pk")
        )

    def _create_tutor_features(self):
        through = TutorProfile.teaching_features.through
        tutor_field = next(
            field
            for field in through._meta.fields
            if getattr(field, "remote_field", None)
            and field.remote_field.model is TutorProfile
        )
        feature_field = next(
            field
            for field in through._meta.fields
            if getattr(field, "remote_field", None)
            and field.remote_field.model is TeachingFeature
        )
        existing = set(
            through.objects.filter(
                **{f"{tutor_field.attname}__in": [tutor.pk for tutor in self.tutors]}
            ).values_list(tutor_field.attname, feature_field.attname)
        )
        candidates = []
        for index, tutor in enumerate(self.tutors):
            self._seed_faker(f"tutor-features-{index}")
            features = self.faker.random_elements(
                elements=self.features,
                length=min(self.features_per_tutor, len(self.features)),
                unique=True,
            )
            for feature in features:
                key = (tutor.pk, feature.pk)
                if key not in existing:
                    existing.add(key)
                    candidates.append(
                        through(
                            **{
                                tutor_field.attname: tutor.pk,
                                feature_field.attname: feature.pk,
                            }
                        )
                    )
        self._bulk_create(through, candidates)

    def _create_tutor_education(self):
        candidates = []
        for tutor_index, tutor in enumerate(self.tutors):
            for entry_index in range(self.education_per_tutor):
                self._seed_faker(f"education-{tutor_index}-{entry_index}")
                years_ago = self.faker.random_int(min=3, max=9)
                start_date = self.today - timedelta(days=years_ago * 365)
                duration = self.faker.random_int(min=2, max=4)
                calculated_end = start_date + timedelta(days=duration * 365)
                end_date = (
                    None
                    if self.faker.boolean(chance_of_getting_true=20)
                    else min(calculated_end, self.today)
                )
                candidates.append(
                    Education(
                        tutor=tutor,
                        school_name=(
                            f"{self.faker.city()} University "
                            f"{self.seed}-{entry_index + 1}"
                        ),
                        qualification=(
                            f"{self.faker.random_element(('BSc', 'BA', 'MSc', 'MA', 'PGCE'))} "
                            f"{self.subjects[(tutor_index + entry_index) % len(self.subjects)].name}"
                        ),
                        start_date=start_date,
                        end_date=end_date,
                    )
                )
        self._create_missing(
            Education,
            candidates,
            ("tutor_id", "school_name", "qualification"),
            scope_field="tutor_id",
            scope_values=[tutor.pk for tutor in self.tutors],
        )

    def _create_tutor_qualifications(self):
        existing = set(
            TutorQualification.objects.filter(
                tutor__in=self.tutors,
            ).values_list("tutor_id", "subject_id", "level", "grade")
        )
        levels = list(TutorQualification.Level.values)
        candidates = []
        for tutor_index, tutor in enumerate(self.tutors):
            for item_index in range(self.qualifications_per_tutor):
                self._seed_faker(f"qualification-{tutor_index}-{item_index}")
                subject = self.subjects[
                    (tutor_index + item_index) % len(self.subjects)
                ]
                level = levels[(tutor_index + item_index) % len(levels)]
                grade = self.faker.random_element(
                    ("A*", "A", "B", "Merit", "Distinction")
                )
                key = (tutor.pk, subject.pk, level, grade)
                if key not in existing:
                    existing.add(key)
                    candidates.append(
                        TutorQualification(
                            tutor=tutor,
                            subject=subject,
                            level=level,
                            grade=grade,
                        )
                    )
        self._bulk_create(TutorQualification, candidates)

    def _create_subject_offers(self):
        combinations = [
            (subject, level)
            for subject in self.subjects
            for level in TeachingLevel.values
        ]
        existing = set(
            SubjectOffered.objects.filter(
                tutor__in=self.tutors,
            ).values_list("tutor_id", "subject_id", "level")
        )
        candidates = []
        for tutor_index, tutor in enumerate(self.tutors):
            offset = (tutor_index * 7) % len(combinations)
            current_count = sum(
                1 for tutor_id, _, _ in existing if tutor_id == tutor.pk
            )
            for item_index in range(len(combinations)):
                if current_count >= self.subject_offers_per_tutor:
                    break
                subject, level = combinations[(offset + item_index) % len(combinations)]
                key = (tutor.pk, subject.pk, level)
                if key in existing:
                    continue
                existing.add(key)
                self._seed_faker(f"subject-offer-{tutor_index}-{item_index}")
                price = Decimal(
                    self.faker.random_int(min=1500, max=9000)
                ) / Decimal("100")
                candidates.append(
                    SubjectOffered(
                        tutor=tutor,
                        subject=subject,
                        level=level,
                        price_per_hour=price,
                    )
                )
                current_count += 1
        self._bulk_create(SubjectOffered, candidates)
        self.offers_by_tutor = {
            tutor.pk: list(
                SubjectOffered.objects.filter(tutor=tutor)
                .select_related("subject")
                .order_by("pk")
            )
            for tutor in self.tutors
        }

    def _create_availability_slots(self):
        all_slots = [
            (day, period)
            for day, _ in AvailabilitySlot.Day.choices
            for period in AvailabilityPeriod.values
        ]
        existing = set(
            AvailabilitySlot.objects.filter(tutor__in=self.tutors)
            .values_list("tutor_id", "day", "period")
        )
        candidates = []
        for tutor_index, tutor in enumerate(self.tutors):
            self._seed_faker(f"availability-{tutor_index}")
            choices = self.faker.random_elements(
                elements=all_slots,
                length=len(all_slots),
                unique=True,
            )
            current_count = sum(1 for tutor_id, _, _ in existing if tutor_id == tutor.pk)
            for day, period in choices:
                if current_count >= self.availability_slots_per_tutor:
                    break
                key = (tutor.pk, day, period)
                if key in existing:
                    continue
                existing.add(key)
                candidates.append(
                    AvailabilitySlot(tutor=tutor, day=day, period=period)
                )
                current_count += 1
        self._bulk_create(AvailabilitySlot, candidates)
        self.availability_by_tutor = {
            tutor.pk: list(
                AvailabilitySlot.objects.filter(tutor=tutor).order_by("day", "period")
            )
            for tutor in self.tutors
        }

    def _create_tutor_badges(self):
        self._seed_faker("tutor-badges")
        existing = set(
            TutorBadge.objects.filter(tutor__in=self.tutors)
            .values_list("tutor_id", "badge_type_id", "status")
        )
        candidates = []
        for tutor_index, tutor in enumerate(self.tutors):
            selected = []
            if self.badges_per_tutor:
                identity = next(
                    item for item in self.badge_types if item.code == "IDENTITY"
                )
                selected.append((identity, TutorBadge.Status.APPROVED))
            if self.badges_per_tutor > 1:
                dbs = next(
                    item for item in self.badge_types if item.code == "ENHANCED_DBS"
                )
                selected.append((dbs, TutorBadge.Status.APPROVED))
            other_types = [
                item
                for item in self.badge_types
                if item.code not in {"IDENTITY", "ENHANCED_DBS"}
            ]
            additional_statuses = (
                TutorBadge.Status.PENDING,
                TutorBadge.Status.REJECTED,
                TutorBadge.Status.EXPIRED,
                TutorBadge.Status.APPROVED,
            )
            for item_index in range(max(0, self.badges_per_tutor - len(selected))):
                badge_type = other_types[
                    (tutor_index + item_index) % len(other_types)
                ]
                status = additional_statuses[
                    (tutor_index + item_index) % len(additional_statuses)
                ]
                selected.append((badge_type, status))

            for badge_type, status in selected:
                key = (tutor.pk, badge_type.pk, status)
                if key in existing:
                    continue
                existing.add(key)
                requires_recheck = badge_type.code in {
                    "ENHANCED_DBS",
                    "SC_CLEARANCE",
                }
                approved = status == TutorBadge.Status.APPROVED
                expired = status == TutorBadge.Status.EXPIRED
                candidates.append(
                    TutorBadge(
                        tutor=tutor,
                        badge_type=badge_type,
                        status=status,
                        tutor_note=(
                            "A school contact can confirm this credential."
                            if badge_type.code == "TRUSTED_BY_SCHOOL"
                            else "Sample application for local testing."
                        ),
                        reviewed_by=(
                            self.admin_users[0]
                            if (
                                approved
                                or status in {
                                    TutorBadge.Status.REJECTED,
                                    TutorBadge.Status.EXPIRED,
                                }
                            )
                            and self.admin_users
                            else None
                        ),
                        reviewed_at=self.now if approved or expired or status == TutorBadge.Status.REJECTED else None,
                        expires_on=(
                            self.today - timedelta(days=30)
                            if expired
                            else self.today + timedelta(days=365)
                            if requires_recheck and approved
                            else None
                        ),
                        rejection_reason=(
                            "Please provide a clearer supporting document."
                            if status == TutorBadge.Status.REJECTED
                            else ""
                        ),
                        certificate_issued_on=(
                            self.today - timedelta(days=180)
                            if badge_type.code == "ENHANCED_DBS" and approved
                            else None
                        ),
                        certificate_original_seen=(
                            badge_type.code == "ENHANCED_DBS" and approved
                        ),
                        certificate_name_matches_identity=(
                            badge_type.code == "ENHANCED_DBS" and approved
                        ),
                        children_barred_list_included=(
                            badge_type.code == "ENHANCED_DBS" and approved
                        ),
                    )
                )
        self._bulk_create(TutorBadge, candidates)
        self._create_tutor_badge_audits()

    def _create_tutor_badge_audits(self):
        applications = list(
            TutorBadge.objects.filter(tutor__in=self.tutors)
            .select_related("badge_type")
        )
        existing = set(
            TutorBadgeAudit.objects.filter(
                application_id__in=[application.pk for application in applications],
            ).values_list("application_id", "new_status")
        )
        candidates = []
        for application in applications:
            key = (application.pk, application.status)
            if key in existing:
                continue
            existing.add(key)
            candidates.append(
                TutorBadgeAudit(
                    tutor_badge=application,
                    application_id=application.pk,
                    tutor_profile_id=application.tutor_id,
                    badge_code=application.badge_type.code,
                    changed_by=application.reviewed_by or (
                        self.admin_users[0] if self.admin_users else None
                    ),
                    previous_status="NEW",
                    new_status=application.status,
                    reason=application.rejection_reason,
                    details={"source": "bake", "seed": self.seed},
                )
            )
        self._bulk_create(TutorBadgeAudit, candidates)

    def _create_favourites(self):
        existing = set(
            Favourite.objects.filter(user__in=self.student_users)
            .values_list("user_id", "tutor_id")
        )
        candidates = []
        for student_index, student in enumerate(self.student_users):
            self._seed_faker(f"favourites-{student_index}")
            tutors = self.faker.random_elements(
                elements=self.tutors,
                length=min(self.favourites_per_student, len(self.tutors)),
                unique=True,
            )
            for tutor in tutors:
                key = (student.pk, tutor.pk)
                if key not in existing:
                    existing.add(key)
                    candidates.append(Favourite(user=student, tutor=tutor))
        self._bulk_create(Favourite, candidates)

    def _create_parent_links(self):
        self.parent_for_student = {}
        if not self.parent_users or not self.parent_links_per_minor:
            return []
        existing = {
            link.student_id: link
            for link in ParentLink.objects.filter(student__in=self.student_users)
        }
        first_minor_id = self.minor_students[0].pk if self.minor_students else None
        candidates = []
        requested_dates = {}
        self._seed_faker("parent-links")
        for index, student in enumerate(self.minor_students):
            parent = self.parent_users[index % len(self.parent_users)]
            link = existing.get(student.pk)
            if link is not None:
                if link.status == ParentLink.Status.APPROVED:
                    self.parent_for_student[student.pk] = parent if link.parent_id != parent.pk else link.parent
                continue
            status = (
                ParentLink.Status.APPROVED
                if student.pk == first_minor_id
                else self.faker.random_element(
                    (
                        ParentLink.Status.APPROVED,
                        ParentLink.Status.APPROVED,
                        ParentLink.Status.PENDING,
                        ParentLink.Status.REJECTED,
                    )
                )
            )
            approved = status == ParentLink.Status.APPROVED
            requested_at = self.now - timedelta(
                days=self.faker.random_int(min=20, max=90)
            )
            decided_at = (
                min(
                    requested_at + timedelta(
                        days=self.faker.random_int(min=2, max=14)
                    ),
                    self.now - timedelta(days=1),
                )
                if status != ParentLink.Status.PENDING
                else None
            )
            link = ParentLink(
                student=student,
                parent=parent,
                status=status,
                requested_at=requested_at,
                decided_at=decided_at,
                consent_given_at=decided_at if approved else None,
                consent_given_by=parent if approved else None,
            )
            candidates.append(link)
            requested_dates[student.pk] = requested_at
            if approved:
                self.parent_for_student[student.pk] = parent
        created_links = self._create_missing(
            ParentLink,
            candidates,
            ("student_id",),
            scope_field="student_id",
            scope_values=[student.pk for student in self.minor_students],
        )
        for link in created_links:
            link.requested_at = requested_dates[link.student_id]
            link.created_at = link.requested_at
        self._bulk_update(
            ParentLink,
            created_links,
            ("created_at", "requested_at"),
        )
        for link in ParentLink.objects.filter(
            student__in=self.minor_students,
            status=ParentLink.Status.APPROVED,
        ).select_related("parent"):
            self.parent_for_student[link.student_id] = link.parent
        return candidates

    def _create_legal_acceptances(self):
        self._seed_faker("account-records")
        users_and_acceptors = []
        for user in (*self.tutor_users, *self.parent_users):
            users_and_acceptors.append((user, user))
        for student in self.student_users:
            acceptor = self.parent_for_student.get(student.pk, student)
            users_and_acceptors.append((student, acceptor))

        terms_version = settings.TERMS_VERSION
        privacy_version = settings.PRIVACY_NOTICE_VERSION
        acceptances = [
            LegalAcceptance(
                user=user,
                accepted_by=accepted_by,
                terms_version=terms_version,
                privacy_version=privacy_version,
                accepted_at=self.now - timedelta(days=self.faker.random_int(min=2, max=90)),
            )
            for user, accepted_by in users_and_acceptors
        ]
        self._create_missing(
            LegalAcceptance,
            acceptances,
            ("user_id", "terms_version", "privacy_version"),
            scope_field="user_id",
            scope_values=[user.pk for user, _ in users_and_acceptors],
        )

    def _create_parent_link_lookup_limits(self):
        lookup_limits = []
        for index, student in enumerate(self.student_users):
            scope = (
                ParentLinkLookupLimit.Scope.USER
                if index % 2 == 0
                else ParentLinkLookupLimit.Scope.IP
            )
            lookup_limits.append(
                ParentLinkLookupLimit(
                    scope=scope,
                    key=f"bake-{self.seed}-{scope.lower()}-{student.pk}",
                    window_started_at=self.now - timedelta(hours=1),
                    failures=self.faker.random_int(min=0, max=4),
                )
            )
        self._create_missing(
            ParentLinkLookupLimit,
            lookup_limits,
            ("scope", "key"),
            scope_field="key",
            scope_values=[item.key for item in lookup_limits],
        )

    def _create_data_export_audits(self):
        exports = [
            DataExportAudit(
                user=student,
                requested_by=self.parent_for_student.get(student.pk, student),
                safeguarding_data_flagged=self.faker.boolean(
                    chance_of_getting_true=15,
                ),
            )
            for student in self.student_users
        ]
        self._create_missing(
            DataExportAudit,
            exports,
            ("user_id", "requested_by_id"),
            scope_field="user_id",
            scope_values=[student.pk for student in self.student_users],
        )

    def _create_deletion_requests(self):
        existing_deletion_users = set(
            DeletionRequest.objects.filter(user__in=self.student_users)
            .values_list("user_id", flat=True)
        )
        deletion_requests = []
        statuses = (
            DeletionRequest.Status.PENDING,
            DeletionRequest.Status.REJECTED,
        )
        for index, student in enumerate(self.student_users):
            if student.pk in existing_deletion_users:
                continue
            self._seed_faker(f"deletion-{index}")
            status = (
                statuses[index % len(statuses)]
                if self.admin_users
                else DeletionRequest.Status.PENDING
            )
            deletion_requests.append(
                DeletionRequest(
                    user=student,
                    requested_by=self.parent_for_student.get(student.pk, student),
                    status=status,
                    reviewed_by=(
                        self.admin_users[0]
                        if status != DeletionRequest.Status.PENDING and self.admin_users
                        else None
                    ),
                    reviewed_at=(
                        self.now - timedelta(days=3)
                        if status != DeletionRequest.Status.PENDING
                        else None
                    ),
                    review_note=(
                        "Sample local-development review."
                        if status != DeletionRequest.Status.PENDING
                        else ""
                    ),
                )
            )
        created_requests = self._bulk_create(DeletionRequest, deletion_requests)
        for request in created_requests:
            request.created_at = self.now - timedelta(days=5)
        self._bulk_update(DeletionRequest, created_requests, ("created_at",))

    def _create_account_records(self):
        self._create_legal_acceptances()
        self._create_parent_link_lookup_limits()
        self._create_data_export_audits()
        self._create_deletion_requests()

    def _create_lessons(self):
        self._seed_faker("lessons")
        lessons = []
        existing_counts = {}
        for lesson in Lesson.objects.filter(
            student__in=self.student_users,
            tutor__in=self.tutors,
            status=Lesson.Status.COMPLETED,
        ).select_related("student", "tutor", "subject", "booked_by"):
            existing_counts.setdefault(lesson.student_id, []).append(lesson)

        candidates = []
        for student_index, student in enumerate(self.student_users):
            student_lessons = existing_counts.get(student.pk, [])
            for lesson_index in range(len(student_lessons), self.lessons_per_student):
                if not self.tutors:
                    break
                tutor = self.tutors[
                    (student_index + lesson_index) % len(self.tutors)
                ]
                offers = self.offers_by_tutor[tutor.pk]
                if not offers:
                    continue
                offer = offers[(student_index + lesson_index) % len(offers)]
                duration = self.faker.random_element((30, 60, 90, 120))
                start_at = self.now - timedelta(
                    days=30 + student_index * 2 + lesson_index * 7,
                    hours=self.faker.random_int(min=8, max=18),
                )
                amount = (
                    offer.price_per_hour
                    * Decimal(duration)
                    / Decimal(60)
                ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                booked_by = self.parent_for_student.get(student.pk, student)
                candidates.append(
                    Lesson(
                        tutor=tutor,
                        student=student,
                        booked_by=booked_by,
                        subject=offer.subject,
                        level=offer.level,
                        start_at=start_at,
                        duration_minutes=duration,
                        price_per_hour=offer.price_per_hour,
                        amount=amount,
                        status=Lesson.Status.COMPLETED,
                        responded_at=start_at - timedelta(days=2),
                        outcome_at=start_at + timedelta(minutes=duration),
                        outcome_changed_by=tutor.user,
                        outcome_changed_at=start_at + timedelta(minutes=duration),
                        progress_notes=(
                            f"Made steady progress with {offer.subject.name}."
                        ),
                        homework=(
                            f"Review the practice questions for {offer.subject.name}."
                        ),
                        notes_updated_at=start_at + timedelta(minutes=duration),
                    )
                )
        created_lessons = self._create_missing(
            Lesson,
            candidates,
            ("student_id", "tutor_id", "start_at"),
            scope_field="student_id",
            scope_values=[student.pk for student in self.student_users],
        )
        for lesson in created_lessons:
            lesson.created_at = lesson.start_at - timedelta(days=3)
            lesson.updated_at = lesson.notes_updated_at
        self._bulk_update(
            Lesson,
            created_lessons,
            ("created_at", "updated_at"),
        )
        return list(
            Lesson.objects.filter(
                student__in=self.student_users,
                tutor__in=self.tutors,
                status=Lesson.Status.COMPLETED,
            )
            .select_related("tutor__user", "student", "booked_by", "subject")
            .order_by("start_at", "pk")
        )

    def _create_lesson_requests(self):
        if not self.lesson_requests_per_tutor or not self.tutors:
            return []
        requesters = [
            student
            for student in self.student_users
            if not student.student_profile.is_minor
            or student.pk in self.parent_for_student
        ]
        if not requesters:
            return []
        approved_safeguarding = {}
        safeguarding_badges = TutorBadge.objects.filter(
            tutor__in=self.tutors,
            status=TutorBadge.Status.APPROVED,
            badge_type__code__in=("IDENTITY", "ENHANCED_DBS"),
        ).filter(Q(expires_on__isnull=True) | Q(expires_on__gte=self.today))
        for tutor_id, badge_code in safeguarding_badges.values_list(
            "tutor_id",
            "badge_type__code",
        ):
            approved_safeguarding.setdefault(tutor_id, set()).add(badge_code)

        self._seed_faker("lesson-requests")
        now_uk = timezone.now().astimezone(UK_TIME_ZONE)
        period_start = {
            AvailabilityPeriod.MORNING: time(10, 0),
            AvailabilityPeriod.AFTERNOON: time(14, 0),
            AvailabilityPeriod.EVENING: time(18, 0),
        }
        existing_requests = {}
        for lesson in Lesson.objects.filter(
            tutor__in=self.tutors,
            student__in=requesters,
            status=Lesson.Status.REQUESTED,
        ):
            existing_requests.setdefault((lesson.tutor_id, lesson.student_id), []).append(lesson)

        candidates = []
        request_records = []
        for tutor_index, tutor in enumerate(self.tutors):
            tutor_requesters = [
                student
                for student in requesters
                if (
                    not student.student_profile.is_minor
                    or approved_safeguarding.get(tutor.pk, set())
                    >= {"IDENTITY", "ENHANCED_DBS"}
                )
            ]
            if not tutor_requesters:
                continue
            slots = self.availability_by_tutor.get(tutor.pk, [])
            if not slots:
                continue
            slot = slots[0]
            days_ahead = (slot.day - now_uk.weekday()) % 7
            if days_ahead < 2:
                days_ahead += 7
            start_date = now_uk.date() + timedelta(days=days_ahead)
            start_at = datetime.combine(
                start_date,
                period_start[slot.period],
                tzinfo=UK_TIME_ZONE,
            )
            for request_index in range(self.lesson_requests_per_tutor):
                eligible = tutor_requesters
                if not eligible:
                    break
                student = eligible[(tutor_index + request_index) % len(eligible)]
                existing = existing_requests.get((tutor.pk, student.pk), [])
                if existing:
                    lesson = existing.pop(0)
                    if lesson.start_at <= timezone.now():
                        lesson.start_at = start_at + timedelta(days=7 * request_index)
                        lesson.save(update_fields=("start_at", "updated_at"))
                    request_records.append(lesson)
                    continue

                booked_by = self.parent_for_student.get(student.pk, student)
                offers = self.offers_by_tutor[tutor.pk]
                if not offers:
                    continue
                offer = offers[(tutor_index + request_index) % len(offers)]
                candidates.append(
                    Lesson(
                        tutor=tutor,
                        student=student,
                        booked_by=booked_by,
                        subject=offer.subject,
                        level=offer.level,
                        start_at=start_at + timedelta(days=7 * request_index),
                        duration_minutes=60,
                        price_per_hour=offer.price_per_hour,
                        amount=offer.price_per_hour,
                        status=Lesson.Status.REQUESTED,
                    )
                )

        created = self._create_missing(
            Lesson,
            candidates,
            ("student_id", "tutor_id", "start_at"),
            scope_field="student_id",
            scope_values=[student.pk for student in requesters],
        )
        request_records.extend(created)
        return request_records

    def _create_reschedule_requests(self):
        statuses = (
            RescheduleRequest.Status.DECLINED,
            RescheduleRequest.Status.WITHDRAWN,
        )
        candidates = []
        created_dates = {}
        for index, lesson in enumerate(self.lessons):
            existing = RescheduleRequest.objects.filter(lesson=lesson).count()
            for item_index in range(existing, self.reschedules_per_lesson):
                status = statuses[(index + item_index) % len(statuses)]
                proposed_by = lesson.booked_by
                responded_by = (
                    lesson.tutor.user
                    if proposed_by.pk != lesson.tutor.user_id
                    else lesson.student
                )
                reason = (
                    f"Sample schedule change {self.seed}-{lesson.pk}-{item_index + 1}."
                )
                request = RescheduleRequest(
                    lesson=lesson,
                    created_at=lesson.start_at - timedelta(
                        days=10 + item_index
                    ),
                    new_start_at=lesson.start_at + timedelta(days=7 + item_index),
                    reason=reason,
                    proposed_by=proposed_by,
                    status=status,
                    responded_by=(
                        responded_by
                        if status in {
                            RescheduleRequest.Status.ACCEPTED,
                            RescheduleRequest.Status.DECLINED,
                        }
                        else None
                    ),
                    responded_at=(
                        lesson.start_at - timedelta(days=1)
                        if status in {
                            RescheduleRequest.Status.ACCEPTED,
                            RescheduleRequest.Status.DECLINED,
                        }
                        else None
                    ),
                )
                candidates.append(request)
                created_dates[reason] = request.created_at
        created_requests = self._create_missing(
            RescheduleRequest,
            candidates,
            ("lesson_id", "reason"),
            scope_field="lesson_id",
            scope_values=[lesson.pk for lesson in self.lessons],
        )
        for request in created_requests:
            request.created_at = created_dates[request.reason]
        self._bulk_update(
            RescheduleRequest,
            created_requests,
            ("created_at",),
        )

    def _create_payment_records(self):
        self._create_stripe_checkouts()
        entries = self._create_payment_entries()
        self._create_payment_receipts(entries)
        self._create_stripe_webhook_events()

    def _create_stripe_checkouts(self):
        existing = {
            checkout.lesson_id: checkout
            for checkout in StripeCheckout.objects.filter(lesson__in=self.lessons)
        }
        statuses = (
            StripeCheckout.Status.OPEN,
            StripeCheckout.Status.FAILED,
            StripeCheckout.Status.PAID,
            StripeCheckout.Status.REFUNDED,
            StripeCheckout.Status.REFUND_PENDING,
        )
        candidates = []
        self._seed_faker("stripe-checkouts")
        for index, lesson in enumerate(self.lessons):
            if lesson.pk in existing:
                continue
            status = statuses[index % len(statuses)]
            checkout = StripeCheckout(
                lesson=lesson,
                payer=lesson.booked_by,
                amount=lesson.amount,
                currency="GBP",
                status=status,
                session_id=f"cs_test_bake_{self.seed}_{lesson.pk}",
                session_expires_at=(
                    self.now + timedelta(days=1)
                    if status == StripeCheckout.Status.OPEN
                    else None
                ),
                payment_intent_id=(
                    f"pi_bake_{self.seed}_{lesson.pk}"
                    if status in {
                        StripeCheckout.Status.PAID,
                        StripeCheckout.Status.REFUNDED,
                        StripeCheckout.Status.REFUND_PENDING,
                    }
                    else ""
                ),
                refund_id=(
                    f"re_bake_{self.seed}_{lesson.pk}"
                    if status == StripeCheckout.Status.REFUNDED
                    else ""
                ),
                refund_required=status == StripeCheckout.Status.REFUND_PENDING,
            )
            candidates.append(checkout)
        self._create_missing(
            StripeCheckout,
            candidates,
            ("lesson_id",),
            scope_field="lesson_id",
            scope_values=[lesson.pk for lesson in self.lessons],
        )
        self.checkouts_by_lesson = {
            checkout.lesson_id: checkout
            for checkout in StripeCheckout.objects.filter(lesson__in=self.lessons)
        }

    def _create_payment_entries(self):
        existing = {}
        for entry in PaymentEntry.objects.filter(lesson__in=self.lessons):
            existing.setdefault(entry.lesson_id, []).append(entry)
        candidates = []
        for index, lesson in enumerate(self.lessons):
            if existing.get(lesson.pk):
                continue
            checkout = self.checkouts_by_lesson[lesson.pk]
            if checkout.status == StripeCheckout.Status.OPEN:
                continue
            use_stripe = checkout.status in {
                StripeCheckout.Status.PAID,
                StripeCheckout.Status.REFUNDED,
                StripeCheckout.Status.REFUND_PENDING,
            }
            method = (
                PaymentEntry.Method.STRIPE
                if use_stripe
                else self.faker.random_element(
                    (
                        PaymentEntry.Method.CASH,
                        PaymentEntry.Method.BANK_TRANSFER,
                        PaymentEntry.Method.OTHER,
                    )
                )
            )
            payment = PaymentEntry(
                lesson=lesson,
                type=PaymentEntry.Type.PAID,
                amount=lesson.amount,
                method=method,
                note=f"Sample payment {self.seed}-{lesson.pk}.",
                recorded_by=lesson.tutor.user,
                payer=lesson.booked_by,
                stripe_checkout=checkout if use_stripe else None,
                stripe_object_id=(
                    f"ch_bake_{self.seed}_{lesson.pk}"
                    if use_stripe
                    else None
                ),
            )
            candidates.append(payment)
            if checkout.status == StripeCheckout.Status.REFUNDED:
                candidates.append(
                    PaymentEntry(
                        lesson=lesson,
                        type=PaymentEntry.Type.REFUNDED,
                        amount=lesson.amount,
                        method=PaymentEntry.Method.STRIPE,
                        note=f"Sample Stripe refund {self.seed}-{lesson.pk}.",
                        recorded_by=lesson.tutor.user,
                        payer=lesson.booked_by,
                        stripe_checkout=checkout,
                        stripe_object_id=f"rf_bake_{self.seed}_{lesson.pk}",
                    )
                )
        return self._bulk_create(PaymentEntry, candidates)

    def _create_payment_receipts(self, new_entries):
        entries_by_id = {
            entry.pk: entry
            for entry in new_entries
            if entry.pk is not None
        }
        if self.lessons:
            entries_by_id.update(
                {
                    entry.pk: entry
                    for entry in PaymentEntry.objects.filter(
                        lesson__in=self.lessons,
                        type__in=(
                            PaymentEntry.Type.PAID,
                            PaymentEntry.Type.REFUNDED,
                        ),
                    )
                }
            )
        entries = list(entries_by_id.values())
        existing_ids = set(
            PaymentReceipt.objects.filter(entry__in=entries)
            .values_list("entry_id", flat=True)
        )
        receipts = [
            PaymentReceipt(entry=entry)
            for entry in entries
            if entry.pk not in existing_ids
            and entry.type != PaymentEntry.Type.REVERSAL
        ]
        self._bulk_create(PaymentReceipt, receipts)

    def _create_stripe_webhook_events(self):
        self._seed_faker("stripe-webhooks")
        candidates = []
        for checkout in self.checkouts_by_lesson.values():
            event_type = (
                "charge.refunded"
                if checkout.status == StripeCheckout.Status.REFUNDED
                else "checkout.session.completed"
                if checkout.status == StripeCheckout.Status.PAID
                else "checkout.session.expired"
                if checkout.status == StripeCheckout.Status.FAILED
                else "refund.updated"
                if checkout.status == StripeCheckout.Status.REFUND_PENDING
                else "checkout.session.created"
            )
            candidates.append(
                StripeWebhookEvent(
                    event_id=f"evt_bake_{self.seed}_{checkout.pk}",
                    event_type=event_type,
                )
            )
        self._create_missing(
            StripeWebhookEvent,
            candidates,
            ("event_id",),
            scope_field="event_id",
            scope_values=[item.event_id for item in candidates],
        )

    def _create_conversations(self):
        candidates = []
        for student_index, student in enumerate(self.student_users):
            if not self.tutors:
                continue
            for item_index in range(self.conversations_per_student):
                tutor = self.tutors[
                    (student_index + item_index) % len(self.tutors)
                ]
                candidates.append(Conversation(tutor=tutor, student=student))
        self._create_missing(
            Conversation,
            candidates,
            ("tutor_id", "student_id"),
            scope_field="student_id",
            scope_values=[student.pk for student in self.student_users],
        )
        return list(
            Conversation.objects.filter(
                tutor__in=self.tutors,
                student__in=self.student_users,
            ).select_related("student", "tutor__user")
        )

    def _create_messages(self, conversations):
        texts = (
            "Could we review the practice questions from our last lesson?",
            "That approach made the topic much clearer, thank you.",
            "I will try the next set of exercises before we meet.",
            "Please let me know which topic would be useful to prepare.",
        )
        existing_counts = {}
        for message in Message.objects.filter(conversation__in=conversations):
            existing_counts[message.conversation_id] = (
                existing_counts.get(message.conversation_id, 0) + 1
            )
        candidates = []
        for index, conversation in enumerate(conversations):
            count = existing_counts.get(conversation.pk, 0)
            participants = (conversation.student, conversation.tutor.user)
            for message_index in range(count, self.messages_per_conversation):
                candidates.append(
                    Message(
                        conversation=conversation,
                        sender=participants[message_index % 2],
                        body=texts[(index + message_index) % len(texts)],
                    )
                )
        self._bulk_create(Message, candidates)
        return list(
            Message.objects.filter(conversation__in=conversations)
            .select_related("conversation", "sender")
            .order_by("conversation_id", "created_at", "pk")
        )

    def _create_questions(self):
        existing_questions = set(
            TutorQuestion.objects.filter(tutor__in=self.tutors)
            .values_list("tutor_id", "question")
        )
        candidates = []
        created_dates = {}
        self._seed_faker("tutor-questions")
        for tutor_index, tutor in enumerate(self.tutors):
            offers = self.offers_by_tutor[tutor.pk]
            for item_index in range(self.questions_per_tutor):
                if not offers or not self.student_users:
                    continue
                offer = offers[(tutor_index + item_index) % len(offers)]
                question_text = (
                    f"What is a good way to practise {offer.subject.name} "
                    f"for {offer.get_level_display()}?"
                )
                if item_index:
                    question_text += f" (question {item_index + 1})"
                key = (tutor.pk, question_text)
                if key in existing_questions:
                    continue
                existing_questions.add(key)
                created_at = self.now - timedelta(days=14 + item_index)
                answered = self.faker.boolean(chance_of_getting_true=75)
                candidates.append(
                    TutorQuestion(
                        tutor=tutor,
                        asker=self.student_users[
                            (tutor_index + item_index) % len(self.student_users)
                        ],
                        subject=offer.subject,
                        question=question_text,
                        created_at=created_at,
                        answer=(
                            f"Start with short exercises and build confidence "
                            f"with {offer.subject.name}."
                            if answered
                            else ""
                        ),
                        answered_at=(
                            created_at + timedelta(days=2)
                            if answered
                            else None
                        ),
                    )
                )
                created_dates[question_text] = created_at
        created_questions = self._bulk_create(TutorQuestion, candidates)
        for question in created_questions:
            question.created_at = created_dates[question.question]
        self._bulk_update(
            TutorQuestion,
            created_questions,
            ("created_at",),
        )
        return list(TutorQuestion.objects.filter(tutor__in=self.tutors))

    def _create_reviews(self):
        self._seed_faker("reviews")
        existing = set(
            Review.objects.filter(tutor__in=self.tutors)
            .values_list("tutor_id", "reviewer_id")
        )
        candidates = []
        for tutor_index, tutor in enumerate(self.tutors):
            for item_index in range(self.reviews_per_tutor):
                if not self.student_users:
                    continue
                reviewer = self.student_users[
                    (tutor_index + item_index) % len(self.student_users)
                ]
                key = (tutor.pk, reviewer.pk)
                if key in existing:
                    continue
                existing.add(key)
                candidates.append(
                    Review(
                        tutor=tutor,
                        reviewer=reviewer,
                        rating=self.faker.random_element((3, 4, 4, 5)),
                        text=(
                            "The tutor explained each step clearly and helped "
                            "me feel more confident with the subject."
                        ),
                    )
                )
        self._bulk_create(Review, candidates)
        return list(
            Review.objects.filter(tutor__in=self.tutors).select_related(
                "tutor",
                "reviewer",
            )
        )

    def _create_comments(self, questions, reviews):
        targets = [
            *((question, "question") for question in questions),
            *((review, "review") for review in reviews),
        ]
        existing_counts = {}
        for comment in CommunityComment.objects.filter(
            question__in=questions,
        ):
            existing_counts[("question", comment.question_id)] = (
                existing_counts.get(("question", comment.question_id), 0) + 1
            )
        for comment in CommunityComment.objects.filter(review__in=reviews):
            existing_counts[("review", comment.review_id)] = (
                existing_counts.get(("review", comment.review_id), 0) + 1
            )
        candidates = []
        for index, (target, target_type) in enumerate(targets):
            if not self.student_users:
                break
            count = existing_counts.get((target_type, target.pk), 0)
            for item_index in range(count, self.comments_per_content):
                author = self.student_users[
                    (index + item_index) % len(self.student_users)
                ]
                body = (
                    "Thank you for sharing this helpful advice."
                    if target_type == "question"
                    else "This lesson helped me understand the topic better."
                )
                candidates.append(
                    CommunityComment(
                        question=target if target_type == "question" else None,
                        review=target if target_type == "review" else None,
                        author=author,
                        body=body,
                    )
                )
        self._bulk_create(CommunityComment, candidates)
        return list(
            CommunityComment.objects.filter(
                Q(question__in=questions) | Q(review__in=reviews)
            ).select_related("question", "review", "author")
        )

    def _create_reactions(self, questions, reviews, comments):
        targets = [
            *((item, ContentType.objects.get_for_model(TutorQuestion)) for item in questions),
            *((item, ContentType.objects.get_for_model(Review)) for item in reviews),
            *((item, ContentType.objects.get_for_model(CommunityComment)) for item in comments),
        ]
        existing = set(
            Reaction.objects.filter(user__in=self.student_users)
            .values_list(
                "user_id",
                "target_content_type_id",
                "target_object_id",
            )
        )
        candidates = []
        for target_index, (target, content_type) in enumerate(targets):
            if not self.student_users:
                break
            self._seed_faker(f"reactions-{target_index}")
            owner_id = (
                getattr(target, "reviewer_id", None)
                or getattr(target, "author_id", None)
                or getattr(target, "asker_id", None)
            )
            eligible_users = [
                user for user in self.student_users if user.pk != owner_id
            ]
            selected = self.faker.random_elements(
                elements=eligible_users,
                length=min(self.reactions_per_content, len(eligible_users)),
                unique=True,
            )
            for user in selected:
                key = (user.pk, content_type.pk, target.pk)
                if key in existing:
                    continue
                existing.add(key)
                candidates.append(
                    Reaction(
                        user=user,
                        target_content_type=content_type,
                        target_object_id=target.pk,
                        reaction=self.faker.random_element(Reaction.Kind.values),
                    )
                )
        self._bulk_create(Reaction, candidates)

    def _create_reports(self, messages):
        tutor_type = ContentType.objects.get_for_model(TutorProfile)
        message_type = ContentType.objects.get_for_model(Message)
        existing = set(
            Report.objects.filter(
                reporter__in=self.student_users,
            ).values_list(
                "reporter_id",
                "target_content_type_id",
                "target_object_id",
                "details",
            )
        )
        candidates = []
        categories = list(Report.Category.values)
        statuses = list(Report.Status.values)
        for tutor_index, tutor in enumerate(self.tutors):
            for item_index in range(self.reports_per_tutor):
                if not self.student_users:
                    break
                reporter = self.student_users[
                    (tutor_index + item_index) % len(self.student_users)
                ]
                details = (
                    f"Sample {self.seed} report {tutor_index}-{item_index}: "
                    "please review this content."
                )
                key = (reporter.pk, tutor_type.pk, tutor.pk, details)
                if key in existing:
                    continue
                existing.add(key)
                status = statuses[(tutor_index + item_index) % len(statuses)]
                candidates.append(
                    Report(
                        reporter=reporter,
                        target_content_type=tutor_type,
                        target_object_id=tutor.pk,
                        category=categories[(tutor_index + item_index) % len(categories)],
                        details=details,
                        status=status,
                        handled_by=(
                            self.admin_users[0]
                            if status in {
                                Report.Status.RESOLVED,
                                Report.Status.DISMISSED,
                            }
                            and self.admin_users
                            else None
                        ),
                        notes=(
                            "Sample staff review note."
                            if status in {
                                Report.Status.RESOLVED,
                                Report.Status.DISMISSED,
                            }
                            else ""
                        ),
                    )
                )

        message_reports = []
        for index, message in enumerate(messages):
            if not self.student_users:
                break
            reporter = self.student_users[index % len(self.student_users)]
            details = f"Sample {self.seed} conversation report {message.pk}."
            key = (reporter.pk, message_type.pk, message.pk, details)
            if key in existing:
                continue
            existing.add(key)
            message_reports.append(
                Report(
                    reporter=reporter,
                    target_content_type=message_type,
                    target_object_id=message.pk,
                    category=Report.Category.OTHER,
                    details=details,
                )
            )
        candidates.extend(message_reports)
        self._bulk_create(Report, candidates)
        return list(
            Report.objects.filter(reporter__in=self.student_users)
            .select_related("target_content_type")
        )

    def _create_staff_conversation_audits(self, messages, reports):
        message_report_by_target = {
            report.target_object_id: report
            for report in reports
            if report.target_content_type.model == "message"
        }
        existing = set(
            StaffConversationAccessAudit.objects.filter(
                report__in=reports,
            ).values_list("report_id", "conversation_id")
        )
        candidates = []
        if not self.admin_users:
            return
        for message in messages:
            report = message_report_by_target.get(message.pk)
            if report is None:
                continue
            key = (report.pk, message.conversation_id)
            if key in existing:
                continue
            existing.add(key)
            candidates.append(
                StaffConversationAccessAudit(
                    actor=self.admin_users[0],
                    report=report,
                    conversation_id=message.conversation_id,
                )
            )
        self._bulk_create(StaffConversationAccessAudit, candidates)

    def _create_contact_enquiries(self):
        existing_emails = set(
            ContactEnquiry.objects.filter(
                email__startswith=f"bake-{self.seed}-contact-",
            ).values_list("email", flat=True)
        )
        self._seed_faker("contact-enquiries")
        candidates = []
        for index in range(1, self.contact_enquiries + 1):
            email = f"bake-{self.seed}-contact-{index}@example.test"
            if email in existing_emails:
                continue
            self._seed_faker(f"contact-enquiry-{index}")
            handled = (
                bool(self.admin_users)
                and self.faker.boolean(chance_of_getting_true=30)
            )
            candidates.append(
                ContactEnquiry(
                    name=self.faker.name()[:120],
                    email=email,
                    subject=f"Sample enquiry {index}: tutoring information",
                    message=(
                        "Please share more information about the tutoring "
                        "service and available subjects."
                    ),
                    handled=handled,
                    handled_by=self.admin_users[0] if handled else None,
                    handled_at=self.now - timedelta(days=1) if handled else None,
                )
            )
        created_enquiries = self._bulk_create(ContactEnquiry, candidates)
        for enquiry in created_enquiries:
            enquiry.created_at = self.now - timedelta(days=2)
        self._bulk_update(
            ContactEnquiry,
            created_enquiries,
            ("created_at",),
        )

    def _create_submission_rate_limits(self):
        existing = set(
            SubmissionRateLimit.objects.filter(scope="contact")
            .values_list("key_hash", flat=True)
        )
        candidates = []
        for index in range(1, self.contact_enquiries + 1):
            key = f"bake-{self.seed}-contact-ip-{index}"
            if key in existing:
                continue
            self._seed_faker(f"submission-limit-{index}")
            existing.add(key)
            candidates.append(
                SubmissionRateLimit(
                    scope="contact",
                    key_hash=key,
                    bucket_start=self.now.replace(minute=0, second=0, microsecond=0),
                    count=self.faker.random_int(min=1, max=5),
                )
            )
        self._bulk_create(SubmissionRateLimit, candidates)

    def _create_moderation_audits(self):
        if not self.admin_users:
            return
        user_type = ContentType.objects.get_for_model(USER)
        existing = set(
            ModerationAuditEntry.objects.filter(
                target_content_type=user_type,
                target_object_id__in=[tutor.user_id for tutor in self.tutors],
            ).values_list("target_object_id", "action", "reason")
        )
        candidates = []
        for index, tutor in enumerate(self.tutors):
            action = ModerationAuditEntry.Action.ACCOUNT_RESTORED
            reason = f"Sample moderation audit {self.seed}-{index}."
            key = (tutor.user_id, action, reason)
            if key in existing:
                continue
            existing.add(key)
            candidates.append(
                ModerationAuditEntry(
                    actor=self.admin_users[0],
                    target_content_type=user_type,
                    target_object_id=tutor.user_id,
                    action=action,
                    reason=reason,
                    was_active=False,
                )
            )
        self._bulk_create(ModerationAuditEntry, candidates)

    def _create_community_records(self):
        conversations = self._create_conversations()
        messages = self._create_messages(conversations)
        questions = self._create_questions()
        reviews = self._create_reviews()
        comments = self._create_comments(questions, reviews)
        self._create_reactions(questions, reviews, comments)
        reports = self._create_reports(messages)
        self._create_staff_conversation_audits(messages, reports)
        self._create_contact_enquiries()
        self._create_submission_rate_limits()
        self._create_moderation_audits()

    def _create_notifications(self):
        all_users = [
            *self.tutor_users,
            *self.student_users,
            *self.parent_users,
            *self.admin_users,
        ]
        existing = set(
            Notification.objects.filter(recipient__in=all_users)
            .values_list("dedupe_key", flat=True)
        )
        notification_types = list(Notification.Type.values)
        candidates = []
        for user_index, user in enumerate(all_users):
            for item_index in range(self.notifications_per_user):
                dedupe_key = (
                    f"bake-{self.seed}-notification-{user.pk}-{item_index}"
                )
                if dedupe_key in existing:
                    continue
                existing.add(dedupe_key)
                candidates.append(
                    Notification(
                        recipient=user,
                        type=notification_types[
                            (user_index + item_index) % len(notification_types)
                        ],
                        safe_link="/",
                        dedupe_key=dedupe_key,
                    )
                )
        self._bulk_create(Notification, candidates)
