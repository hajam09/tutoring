import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core import mail
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import ParentLink
from tutors.models import (
    AvailabilityPeriod,
    AvailabilitySlot,
    BadgeType,
    Subject,
    SubjectOffered,
    TeachingLevel,
    TutorBadge,
    TutorProfile,
)

from .models import Lesson, RescheduleRequest
from .services import (
    LessonDecisionError,
    LessonNotFound,
    LessonRequestError,
    accept_lesson_request,
    cancel_lesson,
    create_lesson_request,
    create_reschedule_request,
    decide_reschedule_request,
    decline_lesson_request,
    record_lesson_outcome,
    withdraw_reschedule_request,
)

User = get_user_model()
UK_TIME_ZONE = ZoneInfo("Europe/London")


class LessonFixtureMixin:
    def setUp(self):
        self.subject = Subject.objects.get(name="Mathematics")
        self.other_subject = Subject.objects.get(name="English")
        self.tutor_user = User.objects.create_user(
            email="lesson.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            first_name="Tutor",
            last_name="Example",
            email_verified_at=timezone.now(),
        )
        self.tutor = self.tutor_user.tutor_profile
        self.tutor.is_published = True
        self.tutor.teaches_online = True
        self.tutor.save(update_fields=("is_published", "teaches_online"))
        self.offer = SubjectOffered.objects.create(
            tutor=self.tutor,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            price_per_hour=Decimal("40.00"),
        )
        self.student = self.create_student(
            "adult.student@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=20 * 365),
        )
        self.parent = self.create_parent("lesson.parent@example.com")
        self.other_parent = self.create_parent("other.lesson.parent@example.com")
        self.now_uk = timezone.now().astimezone(UK_TIME_ZONE)
        self.start_at = datetime.combine(
            self.now_uk.date() + timedelta(days=2),
            time(10, 0),
            tzinfo=UK_TIME_ZONE,
        )

    def create_student(self, email, date_of_birth=None, verified=True):
        user = User.objects.create_user(
            email=email,
            role=User.Role.STUDENT,
            password="Valid-password-123",
            email_verified_at=timezone.now() if verified else None,
        )
        user.student_profile.date_of_birth = date_of_birth
        user.student_profile.save(update_fields=("date_of_birth",))
        return user

    def create_parent(self, email, verified=True, active=True):
        return User.objects.create_user(
            email=email,
            role=User.Role.PARENT,
            password="Valid-password-123",
            email_verified_at=timezone.now() if verified else None,
            is_active=active,
        )

    def link(self, student, parent=None, status=ParentLink.Status.APPROVED):
        return ParentLink.objects.create(
            student=student,
            parent=parent or self.parent,
            status=status,
            decided_at=timezone.now(),
        )

    def create_badge(self, code, expires_on=None):
        badge_type = BadgeType.objects.get(code=code)
        return TutorBadge.objects.create(
            tutor=self.tutor,
            badge_type=badge_type,
            status=TutorBadge.Status.APPROVED,
            reviewed_at=timezone.now(),
            expires_on=expires_on,
        )

    def service_request(
        self,
        *,
        requester=None,
        student=None,
        start_at=None,
        subject=None,
        level=TeachingLevel.GCSE,
        duration=60,
    ):
        return create_lesson_request(
            requesting_user=requester or self.student,
            student=student or self.student,
            tutor=self.tutor,
            subject=subject or self.subject,
            level=level,
            start_at=start_at or self.start_at,
            duration_minutes=duration,
        )

    def request_url(self):
        return reverse(
            "bookings:request_lesson",
            kwargs={"tutor_public_id": self.tutor.public_id},
        )

    def form_data(self, **overrides):
        data = {
            "subject": self.subject.pk,
            "level": TeachingLevel.GCSE,
            "start_at": self.start_at.strftime("%Y-%m-%dT%H:%M"),
            "duration_minutes": 60,
        }
        data.update(overrides)
        return data


class LessonScheduleTests(LessonFixtureMixin, TestCase):
    def make_lesson(
        self,
        *,
        student=None,
        tutor=None,
        booked_by=None,
        start_at=None,
        duration=60,
        status=Lesson.Status.REQUESTED,
    ):
        student = student or self.student
        return Lesson.objects.create(
            tutor=tutor or self.tutor,
            student=student,
            booked_by=booked_by or student,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=start_at or self.start_at,
            duration_minutes=duration,
            price_per_hour=Decimal("40.00"),
            amount=Decimal("40.00"),
            status=status,
        )

    def lesson_ids(self, response):
        return [lesson.pk for lesson in response.context["page_obj"].object_list]

    def test_upcoming_and_past_boundaries_status_filter_and_expired_requests(self):
        now = timezone.now()
        spanning_request = self.make_lesson(
            start_at=now - timedelta(minutes=30),
            duration=60,
            status=Lesson.Status.REQUESTED,
        )
        confirmed = self.make_lesson(
            start_at=now + timedelta(hours=1),
            status=Lesson.Status.CONFIRMED,
        )
        ended_at_boundary = self.make_lesson(
            start_at=now - timedelta(minutes=60),
            status=Lesson.Status.CONFIRMED,
        )
        cancelled_future = self.make_lesson(
            start_at=now + timedelta(hours=2),
            status=Lesson.Status.CANCELLED,
        )
        declined = self.make_lesson(
            start_at=now + timedelta(hours=3),
            status=Lesson.Status.DECLINED,
        )
        self.client.force_login(self.student)

        with patch("bookings.views.timezone.now", return_value=now):
            upcoming = self.client.get(reverse("bookings:my_schedule"))
            past = self.client.get(
                reverse("bookings:my_schedule"),
                {"tab": "past"},
            )
            filtered = self.client.get(
                reverse("bookings:my_schedule"),
                {"tab": "past", "status": Lesson.Status.DECLINED},
            )

        self.assertEqual(
            set(self.lesson_ids(upcoming)),
            {spanning_request.pk, confirmed.pk},
        )
        self.assertContains(upcoming, "expired")
        self.assertEqual(
            set(self.lesson_ids(past)),
            {ended_at_boundary.pk, cancelled_future.pk, declined.pk},
        )
        self.assertEqual(self.lesson_ids(filtered), [declined.pk])

    def test_schedule_is_private_and_parents_only_see_currently_approved_children(self):
        own_student_lesson = self.make_lesson(
            start_at=self.start_at,
            status=Lesson.Status.CONFIRMED,
        )
        other_student = self.create_student(
            "schedule.other.student@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=20 * 365),
        )
        other_student_lesson = self.make_lesson(
            student=other_student,
            start_at=self.start_at + timedelta(hours=1),
            status=Lesson.Status.CONFIRMED,
        )
        other_tutor_user = User.objects.create_user(
            email="schedule.other.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        other_tutor_lesson = self.make_lesson(
            tutor=other_tutor_user.tutor_profile,
            start_at=self.start_at + timedelta(hours=2),
            status=Lesson.Status.CONFIRMED,
        )
        self.client.force_login(self.student)
        student_schedule = self.client.get(reverse("bookings:my_schedule"))
        self.assertEqual(
            set(self.lesson_ids(student_schedule)),
            {own_student_lesson.pk, other_tutor_lesson.pk},
        )
        self.assertNotIn(other_student_lesson.pk, self.lesson_ids(student_schedule))
        self.assertNotContains(student_schedule, other_student.email)

        self.client.force_login(self.tutor_user)
        tutor_schedule = self.client.get(reverse("bookings:my_schedule"))
        self.assertEqual(
            self.lesson_ids(tutor_schedule),
            [own_student_lesson.pk, other_student_lesson.pk],
        )
        self.assertNotIn(other_tutor_lesson.pk, self.lesson_ids(tutor_schedule))

        approved_child = self.create_student(
            "schedule.approved.child@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=12 * 365),
        )
        self.link(approved_child)
        approved_child_lesson = self.make_lesson(
            student=approved_child,
            booked_by=self.parent,
            start_at=self.start_at + timedelta(days=1),
        )
        ended_child = self.create_student(
            "schedule.ended.child@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=12 * 365),
        )
        self.link(ended_child, status=ParentLink.Status.ENDED)
        ended_child_lesson = self.make_lesson(
            student=ended_child,
            booked_by=self.parent,
            start_at=self.start_at + timedelta(days=2),
        )
        lapsed_adult = self.create_student(
            "schedule.lapsed.adult@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=20 * 365),
        )
        self.link(lapsed_adult)
        lapsed_adult_lesson = self.make_lesson(
            student=lapsed_adult,
            booked_by=self.parent,
            start_at=self.start_at + timedelta(days=3),
        )
        self.client.force_login(self.parent)
        parent_schedule = self.client.get(
            reverse("bookings:my_schedule"),
            {"tab": "upcoming"},
        )
        self.assertEqual(
            set(self.lesson_ids(parent_schedule)),
            {approved_child_lesson.pk},
        )
        child_schedule = self.client.get(
            reverse("bookings:my_schedule"),
            {"tab": "upcoming", "child": approved_child.pk},
        )
        self.assertEqual(self.lesson_ids(child_schedule), [approved_child_lesson.pk])
        self.assertNotIn(ended_child_lesson.pk, self.lesson_ids(parent_schedule))
        self.assertNotIn(lapsed_adult_lesson.pk, self.lesson_ids(parent_schedule))

    def test_pagination_keeps_filters_and_orders_past_newest_first(self):
        starts = [
            self.start_at + timedelta(days=day)
            for day in range(13)
        ]
        lessons = [
            self.make_lesson(
                start_at=start,
                status=Lesson.Status.DECLINED,
            )
            for start in starts
        ]
        self.client.force_login(self.student)
        response = self.client.get(
            reverse("bookings:my_schedule"),
            {"tab": "past", "status": Lesson.Status.DECLINED},
        )
        self.assertEqual(response.context["page_obj"].paginator.count, 13)
        self.assertEqual(
            self.lesson_ids(response),
            [lesson.pk for lesson in reversed(lessons[1:])],
        )
        self.assertContains(
            response,
            "?tab=past&amp;status=DECLINED&amp;page=2",
        )
        next_page = self.client.get(
            reverse("bookings:my_schedule"),
            {"tab": "past", "status": Lesson.Status.DECLINED, "page": 2},
        )
        self.assertEqual(self.lesson_ids(next_page), [lessons[0].pk])

    def test_uk_time_is_shown_across_dst_and_query_count_is_flat(self):
        now = datetime(2026, 3, 1, 12, tzinfo=UK_TIME_ZONE)
        before_clock_change = datetime(
            2026,
            3,
            29,
            0,
            30,
            tzinfo=ZoneInfo("UTC"),
        )
        after_clock_change = datetime(
            2026,
            3,
            29,
            1,
            30,
            tzinfo=ZoneInfo("UTC"),
        )
        self.make_lesson(
            start_at=before_clock_change,
            status=Lesson.Status.CONFIRMED,
        )
        self.make_lesson(
            start_at=after_clock_change,
            status=Lesson.Status.CONFIRMED,
        )
        self.client.force_login(self.student)
        with patch("bookings.views.timezone.now", return_value=now):
            first_response = self.client.get(reverse("bookings:my_schedule"))
        self.assertContains(first_response, "00:30 GMT")
        self.assertContains(first_response, "02:30 BST")
        self.assertEqual(len(first_response.context["groups"]), 1)

        self.make_lesson(
            start_at=self.start_at,
            status=Lesson.Status.CONFIRMED,
        )
        with CaptureQueriesContext(connection) as one_lesson_queries:
            self.client.get(reverse("bookings:my_schedule"))
        for index in range(6):
            self.make_lesson(
                start_at=self.start_at + timedelta(days=index + 1),
                status=Lesson.Status.CONFIRMED,
            )
        with CaptureQueriesContext(connection) as many_lesson_queries:
            self.client.get(reverse("bookings:my_schedule"))
        self.assertEqual(
            len(one_lesson_queries),
            len(many_lesson_queries),
        )


class LessonRequestTests(LessonFixtureMixin, TestCase):
    def test_only_verified_adult_student_can_request_for_themselves(self):
        lesson = self.service_request()
        self.assertEqual(lesson.status, Lesson.Status.REQUESTED)
        self.assertEqual(lesson.student, self.student)
        self.assertEqual(lesson.booked_by, self.student)
        self.assertEqual(lesson.price_per_hour, Decimal("40.00"))
        self.assertEqual(lesson.amount, Decimal("40.00"))

        minor = self.create_student(
            "minor.self@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=17 * 365),
        )
        self.link(minor)
        with self.assertRaisesMessage(
            LessonRequestError,
            "Only an adult student",
        ):
            self.service_request(requester=minor, student=minor)

        unverified = self.create_student(
            "unverified.self@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=20 * 365),
            verified=False,
        )
        with self.assertRaises(LessonRequestError):
            self.service_request(requester=unverified, student=unverified)
        with self.assertRaises(LessonRequestError):
            self.service_request(requester=self.tutor_user, student=self.student)

    def test_verified_parent_can_request_only_for_an_approved_current_minor(self):
        child = self.create_student(
            "linked.child@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=12 * 365),
        )
        self.link(child)
        self.create_badge("IDENTITY", self.start_at.date())
        self.create_badge("ENHANCED_DBS", self.start_at.date())
        lesson = self.service_request(requester=self.parent, student=child)
        self.assertEqual(lesson.booked_by, self.parent)
        self.assertEqual(lesson.student, child)

        with self.assertRaises(LessonRequestError):
            self.service_request(requester=self.other_parent, student=child)

        adult_child = self.create_student(
            "adult.linked.child@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=20 * 365),
        )
        self.link(adult_child)
        with self.assertRaises(LessonRequestError):
            self.service_request(requester=self.parent, student=adult_child)

        unlinked_child = self.create_student(
            "unlinked.child@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=12 * 365),
        )
        with self.assertRaises(LessonRequestError):
            self.service_request(requester=self.parent, student=unlinked_child)

    def test_inactive_or_unverified_parent_and_lapsed_links_are_refused(self):
        child = self.create_student(
            "lapsed.link.child@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=12 * 365),
        )
        link = self.link(child)
        link.status = ParentLink.Status.ENDED
        link.save(update_fields=("status",))
        with self.assertRaises(LessonRequestError):
            self.service_request(requester=self.parent, student=child)

        link.status = ParentLink.Status.APPROVED
        link.save(update_fields=("status",))
        self.parent.email_verified_at = None
        self.parent.save(update_fields=("email_verified_at",))
        with self.assertRaises(LessonRequestError):
            self.service_request(requester=self.parent, student=child)

        self.parent.email_verified_at = timezone.now()
        self.parent.is_active = False
        self.parent.save(update_fields=("email_verified_at", "is_active"))
        with self.assertRaises(LessonRequestError):
            self.service_request(requester=self.parent, student=child)

    def test_safeguarding_badges_must_be_valid_on_lesson_date(self):
        minor = self.create_student(
            "safeguarding.minor@example.com",
            date_of_birth=self.start_at.date() - timedelta(days=17 * 365),
        )
        self.link(minor)
        self.create_badge("IDENTITY", self.start_at.date())
        with self.assertRaisesMessage(LessonRequestError, "safeguarding"):
            self.service_request(requester=self.parent, student=minor)

        self.create_badge(
            "ENHANCED_DBS",
            self.start_at.date() - timedelta(days=1),
        )
        with self.assertRaisesMessage(LessonRequestError, "safeguarding"):
            self.service_request(requester=self.parent, student=minor)

        TutorBadge.objects.filter(
            tutor=self.tutor,
            badge_type__code="ENHANCED_DBS",
        ).delete()
        TutorBadge.objects.filter(
            tutor=self.tutor,
            badge_type__code="IDENTITY",
        ).delete()
        self.create_badge("ENHANCED_DBS", self.start_at.date())
        with self.assertRaisesMessage(LessonRequestError, "safeguarding"):
            self.service_request(requester=self.parent, student=minor)

        self.create_badge("IDENTITY", self.start_at.date() + timedelta(days=1))
        self.assertEqual(
            self.service_request(requester=self.parent, student=minor).status,
            Lesson.Status.REQUESTED,
        )

    def test_student_age_on_lesson_date_controls_safeguarding_boundary(self):
        birthday = self.start_at.date()
        underage = self.create_student(
            "just.under18@example.com",
            date_of_birth=date(birthday.year - 18, birthday.month, birthday.day)
            + timedelta(days=1),
        )
        self.link(underage)
        self.create_badge("IDENTITY", birthday)
        self.create_badge("ENHANCED_DBS", birthday)
        self.assertEqual(
            self.service_request(requester=self.parent, student=underage).status,
            Lesson.Status.REQUESTED,
        )

        on_birthday = self.create_student(
            "turns18.lesson@example.com",
            date_of_birth=date(birthday.year - 18, birthday.month, birthday.day),
        )
        self.link(on_birthday)
        self.assertEqual(
            self.service_request(requester=self.parent, student=on_birthday).status,
            Lesson.Status.REQUESTED,
        )

        day_after = self.create_student(
            "over18.lesson@example.com",
            date_of_birth=date(birthday.year - 18, birthday.month, birthday.day)
            - timedelta(days=1),
        )
        self.link(day_after)
        self.assertEqual(
            self.service_request(requester=self.parent, student=day_after).status,
            Lesson.Status.REQUESTED,
        )

    def test_tutor_must_be_visible_and_offer_matching_subject_and_level(self):
        with self.assertRaises(LessonRequestError):
            self.service_request(subject=self.other_subject)
        with self.assertRaises(LessonRequestError):
            self.service_request(level=TeachingLevel.A_LEVEL)
        self.tutor.is_published = False
        self.tutor.save(update_fields=("is_published",))
        with self.assertRaisesMessage(LessonRequestError, "not available"):
            self.service_request()

    def test_time_range_duration_and_ninety_day_limit(self):
        for invalid_start, duration in (
            (
                datetime.combine(
                    self.start_at.date(),
                    time(5, 30),
                    tzinfo=UK_TIME_ZONE,
                ),
                30,
            ),
            (
                datetime.combine(
                    self.start_at.date(),
                    time(20, 30),
                    tzinfo=UK_TIME_ZONE,
                ),
                60,
            ),
            (self.start_at, 45),
        ):
            with self.subTest(start=invalid_start, duration=duration):
                with self.assertRaises(LessonRequestError):
                    self.service_request(start_at=invalid_start, duration=duration)

        too_far = self.now_uk + timedelta(days=91)
        too_far = too_far.replace(hour=10, minute=0, second=0, microsecond=0)
        with self.assertRaisesMessage(LessonRequestError, "90 days"):
            self.service_request(start_at=too_far)

    def test_set_availability_requires_every_overlapping_period(self):
        start = datetime.combine(
            self.start_at.date(),
            time(11, 30),
            tzinfo=UK_TIME_ZONE,
        )
        weekday = start.weekday()
        AvailabilitySlot.objects.create(
            tutor=self.tutor,
            day=weekday,
            period=AvailabilityPeriod.MORNING,
        )
        with self.assertRaisesMessage(LessonRequestError, "full lesson period"):
            self.service_request(start_at=start, duration=60)
        AvailabilitySlot.objects.create(
            tutor=self.tutor,
            day=weekday,
            period=AvailabilityPeriod.AFTERNOON,
        )
        self.assertEqual(
            self.service_request(start_at=start, duration=60).status,
            Lesson.Status.REQUESTED,
        )

    def test_duplicate_requests_and_ten_pending_limit(self):
        self.service_request()
        with self.assertRaisesMessage(LessonRequestError, "already exists"):
            self.service_request()

        Lesson.objects.all().delete()
        for index in range(10):
            self.service_request(
                start_at=self.start_at + timedelta(days=index),
            )
        with self.assertRaisesMessage(LessonRequestError, "10 pending"):
            self.service_request(start_at=self.start_at + timedelta(days=11))

        duplicate = Lesson.objects.first()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Lesson.objects.create(
                    tutor=duplicate.tutor,
                    student=duplicate.student,
                    booked_by=duplicate.booked_by,
                    subject=duplicate.subject,
                    level=duplicate.level,
                    start_at=duplicate.start_at,
                    duration_minutes=duplicate.duration_minutes,
                    price_per_hour=duplicate.price_per_hour,
                    amount=duplicate.amount,
                )

    def test_lesson_price_is_copied_and_amount_calculated_at_request_time(self):
        lesson = self.service_request(duration=90)
        self.offer.price_per_hour = Decimal("50.00")
        self.offer.save(update_fields=("price_per_hour",))
        lesson.refresh_from_db()
        self.assertEqual(lesson.price_per_hour, Decimal("40.00"))
        self.assertEqual(lesson.amount, Decimal("60.00"))

    def test_request_view_ignores_tampered_price_and_rejects_subject_and_child(self):
        child = self.create_student(
            "form.child@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=12 * 365),
        )
        self.link(child)
        self.create_badge("IDENTITY", self.start_at.date())
        self.create_badge("ENHANCED_DBS", self.start_at.date())
        self.client.force_login(self.parent)
        response = self.client.post(
            self.request_url(),
            self.form_data(
                student=child.pk,
                price_per_hour="0.01",
                amount="0.01",
            ),
        )
        self.assertRedirects(
            response,
            reverse(
                "bookings:lesson_detail",
                kwargs={"lesson_id": Lesson.objects.get().pk},
            ),
        )
        lesson = Lesson.objects.get()
        self.assertEqual(lesson.price_per_hour, Decimal("40.00"))
        self.assertEqual(lesson.amount, Decimal("40.00"))
        self.assertEqual(lesson.student, child)

        another_child = self.create_student(
            "another.parent.child@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=12 * 365),
        )
        self.link(another_child, parent=self.other_parent)
        response = self.client.post(
            self.request_url(),
            self.form_data(student=another_child.pk),
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("student", response.context["form"].errors)
        response = self.client.post(
            self.request_url(),
            self.form_data(student=child.pk, subject=self.other_subject.pk),
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("subject", response.context["form"].errors)
        self.assertEqual(Lesson.objects.count(), 1)

    def test_student_and_linked_parent_can_view_request_but_others_cannot(self):
        child = self.create_student(
            "view.child@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=12 * 365),
        )
        child.first_name = "Child"
        child.last_name = "StudentPrivate"
        child.save(update_fields=("first_name", "last_name"))
        self.link(child)
        self.create_badge("IDENTITY", self.start_at.date())
        self.create_badge("ENHANCED_DBS", self.start_at.date())
        lesson = self.service_request(requester=self.parent, student=child)
        detail_url = reverse(
            "bookings:lesson_detail",
            kwargs={"lesson_id": lesson.pk},
        )
        self.client.force_login(child)
        self.assertEqual(self.client.get(detail_url).status_code, 200)
        self.client.force_login(self.parent)
        self.assertEqual(self.client.get(detail_url).status_code, 200)
        self.client.force_login(self.other_parent)
        self.assertEqual(self.client.get(detail_url).status_code, 404)
        self.client.force_login(self.tutor_user)
        tutor_response = self.client.get(detail_url)
        self.assertEqual(tutor_response.status_code, 200)
        self.assertContains(tutor_response, f"{self.subject.name} lesson")
        self.assertContains(tutor_response, "Child")
        self.assertNotContains(tutor_response, "StudentPrivate")
        self.assertContains(tutor_response, "A lesson request is waiting for your response.")
        self.assertContains(tutor_response, "Review requests and respond")
        other_tutor = User.objects.create_user(
            email="lesson.detail.other.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        self.client.force_login(other_tutor)
        self.assertEqual(self.client.get(detail_url).status_code, 404)

    def test_request_form_is_role_restricted_and_confirmation_shows_price(self):
        response = self.client.get(self.request_url())
        self.assertRedirects(
            response,
            f"{reverse('accounts:login')}?next={self.request_url()}",
        )
        self.client.force_login(self.tutor_user)
        self.assertEqual(self.client.get(self.request_url()).status_code, 403)
        self.client.force_login(self.student)
        response = self.client.get(self.request_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Back to tutor profile")
        self.assertContains(response, "Preferred date and time")
        self.assertContains(response, "UK local time")
        self.assertContains(response, "What happens next")
        response = self.client.post(self.request_url(), self.form_data())
        lesson = Lesson.objects.get()
        self.assertRedirects(
            response,
            reverse("bookings:lesson_detail", kwargs={"lesson_id": lesson.pk}),
        )
        response = self.client.get(
            reverse("bookings:lesson_detail", kwargs={"lesson_id": lesson.pk}),
        )
        self.assertContains(response, "£40.00")

    def test_parent_request_form_places_student_first_and_explains_selection(self):
        child = self.create_student(
            "request.form.child@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=12 * 365),
        )
        self.link(child)
        self.client.force_login(self.parent)

        response = self.client.get(self.request_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            list(response.context["form"].fields),
            ["student", "subject", "level", "start_at", "duration_minutes"],
        )
        self.assertContains(response, "Student attending the lesson")
        self.assertContains(response, "current approved link")


class LessonDecisionTests(LessonFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.lesson = self.service_request()

    def decision_url(self, lesson=None, decision="accept"):
        return reverse(
            "bookings:respond_to_lesson",
            kwargs={
                "lesson_id": (lesson or self.lesson).pk,
                "decision": decision,
            },
        )

    def test_accept_records_response_and_keeps_the_agreed_price(self):
        self.offer.price_per_hour = Decimal("75.00")
        self.offer.save(update_fields=("price_per_hour",))

        accepted = accept_lesson_request(
            lesson_id=self.lesson.pk,
            tutor_user=self.tutor_user,
        )
        self.assertEqual(accepted.status, Lesson.Status.CONFIRMED)
        self.assertIsNotNone(accepted.responded_at)
        self.assertEqual(accepted.price_per_hour, Decimal("40.00"))
        self.assertEqual(accepted.amount, Decimal("40.00"))
        with self.assertRaisesMessage(LessonDecisionError, "Only a requested"):
            accept_lesson_request(
                lesson_id=self.lesson.pk,
                tutor_user=self.tutor_user,
            )

    def test_decline_records_reason_and_rejects_contact_details(self):
        declined = decline_lesson_request(
            lesson_id=self.lesson.pk,
            tutor_user=self.tutor_user,
            reason="I am unavailable that day.",
        )
        self.assertEqual(declined.status, Lesson.Status.DECLINED)
        self.assertEqual(declined.decline_reason, "I am unavailable that day.")
        self.assertIsNotNone(declined.responded_at)

        second_lesson = self.service_request(
            start_at=self.start_at + timedelta(days=1),
        )
        with self.assertRaisesMessage(LessonDecisionError, "Do not include"):
            decline_lesson_request(
                lesson_id=second_lesson.pk,
                tutor_user=self.tutor_user,
                reason="Email me at unsafe@example.com",
            )
        second_lesson.refresh_from_db()
        self.assertEqual(second_lesson.status, Lesson.Status.REQUESTED)

    def test_only_the_owning_tutor_can_decide(self):
        other_tutor = User.objects.create_user(
            email="other.lesson.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        with self.assertRaises(LessonNotFound):
            accept_lesson_request(
                lesson_id=self.lesson.pk,
                tutor_user=other_tutor,
            )
        self.client.force_login(other_tutor)
        self.assertEqual(
            self.client.get(self.decision_url()).status_code,
            404,
        )

    def test_accept_and_decline_require_get_confirmation_then_confirmed_post(self):
        self.client.force_login(self.tutor_user)
        response = self.client.get(self.decision_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "£40.00")
        self.assertContains(response, 'aria-label="Breadcrumb"')
        self.assertContains(
            response,
            "Accepting confirms the lesson at the proposed time and agreed price",
        )
        self.assertEqual(
            self.client.post(self.decision_url(), {}).status_code,
            200,
        )
        self.lesson.refresh_from_db()
        self.assertEqual(self.lesson.status, Lesson.Status.REQUESTED)
        response = self.client.post(
            self.decision_url(),
            {"confirm": "on"},
        )
        self.assertRedirects(response, reverse("bookings:lesson_requests"))
        self.lesson.refresh_from_db()
        self.assertEqual(self.lesson.status, Lesson.Status.CONFIRMED)
        self.assertEqual(
            self.client.post(
                self.decision_url(),
                {"confirm": "on"},
            ).status_code,
            404,
        )

        declined_lesson = self.service_request(
            start_at=self.start_at + timedelta(days=1),
        )
        decline_response = self.client.get(
            self.decision_url(declined_lesson, "decline"),
        )
        self.assertContains(
            decline_response,
            'aria-describedby="id_decline_reason_help"',
        )
        self.assertContains(
            decline_response,
            "It will be shared with the student.",
        )
        response = self.client.post(
            self.decision_url(declined_lesson, "decline"),
            {
                "confirm": "on",
                "decline_reason": "I cannot make that time.",
            },
        )
        self.assertRedirects(response, reverse("bookings:lesson_requests"))
        declined_lesson.refresh_from_db()
        self.assertEqual(declined_lesson.status, Lesson.Status.DECLINED)

    def test_confirmed_overlaps_for_tutor_or_student_are_blocked(self):
        first = self.lesson
        accept_lesson_request(lesson_id=first.pk, tutor_user=self.tutor_user)

        another_student = self.create_student(
            "another.overlap.student@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=21 * 365),
        )
        tutor_overlap = create_lesson_request(
            requesting_user=another_student,
            student=another_student,
            tutor=self.tutor,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=self.start_at + timedelta(minutes=30),
            duration_minutes=60,
        )
        with self.assertRaisesMessage(LessonDecisionError, "overlaps"):
            accept_lesson_request(
                lesson_id=tutor_overlap.pk,
                tutor_user=self.tutor_user,
            )

        other_tutor_user = User.objects.create_user(
            email="second.overlap.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        other_tutor = other_tutor_user.tutor_profile
        other_tutor.is_published = True
        other_tutor.save(update_fields=("is_published",))
        SubjectOffered.objects.create(
            tutor=other_tutor,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            price_per_hour=Decimal("50.00"),
        )
        student_overlap = create_lesson_request(
            requesting_user=self.student,
            student=self.student,
            tutor=other_tutor,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=self.start_at + timedelta(minutes=30),
            duration_minutes=60,
        )
        with self.assertRaisesMessage(LessonDecisionError, "overlaps"):
            accept_lesson_request(
                lesson_id=student_overlap.pk,
                tutor_user=other_tutor_user,
            )

    def test_back_to_back_confirmed_lessons_are_allowed(self):
        accept_lesson_request(
            lesson_id=self.lesson.pk,
            tutor_user=self.tutor_user,
        )
        next_start = self.start_at + timedelta(minutes=60)
        next_lesson = create_lesson_request(
            requesting_user=self.student,
            student=self.student,
            tutor=self.tutor,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=next_start,
            duration_minutes=60,
        )
        accepted = accept_lesson_request(
            lesson_id=next_lesson.pk,
            tutor_user=self.tutor_user,
        )
        self.assertEqual(accepted.status, Lesson.Status.CONFIRMED)

    def test_safeguarding_badges_are_rechecked_before_acceptance(self):
        minor = self.create_student(
            "revoked.badge.minor@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=17 * 365),
        )
        self.link(minor)
        self.create_badge("IDENTITY", self.start_at.date())
        self.create_badge("ENHANCED_DBS", self.start_at.date())
        lesson = create_lesson_request(
            requesting_user=self.parent,
            student=minor,
            tutor=self.tutor,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=self.start_at,
            duration_minutes=60,
        )
        identity = TutorBadge.objects.get(
            tutor=self.tutor,
            badge_type__code="IDENTITY",
        )
        identity.status = TutorBadge.Status.EXPIRED
        identity.save(update_fields=("status",))
        with self.assertRaisesMessage(LessonDecisionError, "safeguarding"):
            accept_lesson_request(
                lesson_id=lesson.pk,
                tutor_user=self.tutor_user,
            )

    def test_dbs_expiry_after_request_blocks_acceptance(self):
        minor = self.create_student(
            "expired.dbs.minor@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=17 * 365),
        )
        self.link(minor)
        self.create_badge("IDENTITY", self.start_at.date())
        self.create_badge("ENHANCED_DBS", self.start_at.date())
        lesson = create_lesson_request(
            requesting_user=self.parent,
            student=minor,
            tutor=self.tutor,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=self.start_at,
            duration_minutes=60,
        )
        dbs_badge = TutorBadge.objects.get(
            tutor=self.tutor,
            badge_type__code="ENHANCED_DBS",
        )
        dbs_badge.expires_on = self.start_at.date() - timedelta(days=1)
        dbs_badge.save(update_fields=("expires_on",))
        with self.assertRaisesMessage(LessonDecisionError, "safeguarding"):
            accept_lesson_request(
                lesson_id=lesson.pk,
                tutor_user=self.tutor_user,
            )

    def test_past_requests_and_ineligible_accounts_cannot_be_accepted(self):
        self.lesson.start_at = timezone.now() - timedelta(minutes=1)
        self.lesson.save(update_fields=("start_at",))
        with self.assertRaisesMessage(LessonDecisionError, "expired"):
            accept_lesson_request(
                lesson_id=self.lesson.pk,
                tutor_user=self.tutor_user,
            )

        self.lesson.start_at = self.start_at
        self.lesson.save(update_fields=("start_at",))
        self.student.email_verified_at = None
        self.student.save(update_fields=("email_verified_at",))
        with self.assertRaisesMessage(LessonDecisionError, "active and verified"):
            accept_lesson_request(
                lesson_id=self.lesson.pk,
                tutor_user=self.tutor_user,
            )

    def test_parent_link_ended_after_request_blocks_acceptance(self):
        minor = self.create_student(
            "ended.link.minor@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=17 * 365),
        )
        link = self.link(minor)
        self.create_badge("IDENTITY", self.start_at.date())
        self.create_badge("ENHANCED_DBS", self.start_at.date())
        lesson = create_lesson_request(
            requesting_user=self.parent,
            student=minor,
            tutor=self.tutor,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=self.start_at,
            duration_minutes=60,
        )
        link.status = ParentLink.Status.ENDED
        link.save(update_fields=("status",))
        with self.assertRaises(LessonDecisionError):
            accept_lesson_request(
                lesson_id=lesson.pk,
                tutor_user=self.tutor_user,
            )

    def test_parent_cannot_accept_after_student_turns_18(self):
        now = timezone.now()
        birthday = (now + timedelta(days=5)).astimezone(UK_TIME_ZONE).date()
        dob = date(birthday.year - 18, birthday.month, birthday.day)
        minor = self.create_student(
            "turns.eighteen@example.com",
            date_of_birth=dob,
        )
        link = self.link(minor)
        lesson_start = datetime.combine(
            birthday + timedelta(days=2),
            time(10),
            tzinfo=UK_TIME_ZONE,
        )
        self.create_badge("IDENTITY", lesson_start.date())
        self.create_badge("ENHANCED_DBS", lesson_start.date())
        lesson = create_lesson_request(
            requesting_user=self.parent,
            student=minor,
            tutor=self.tutor,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=lesson_start,
            duration_minutes=60,
        )
        link.adult_consent_at = None
        link.save(update_fields=("adult_consent_at",))
        with patch(
            "bookings.services.timezone.now",
            return_value=datetime.combine(
                birthday + timedelta(days=1),
                time(10),
                tzinfo=UK_TIME_ZONE,
            ),
        ):
            with self.assertRaisesMessage(LessonDecisionError, "original booker"):
                accept_lesson_request(
                    lesson_id=lesson.pk,
                    tutor_user=self.tutor_user,
                )

    def test_lesson_requests_show_expired_without_changing_status(self):
        self.lesson.start_at = timezone.now() - timedelta(minutes=5)
        self.lesson.save(update_fields=("start_at",))
        self.client.force_login(self.tutor_user)
        response = self.client.get(reverse("bookings:lesson_requests"))
        self.assertContains(response, "Expired")
        self.assertContains(response, "1 request in your queue.")
        self.assertContains(response, "Adult")
        self.assertNotContains(response, "Accept")
        self.lesson.refresh_from_db()
        self.assertEqual(self.lesson.status, Lesson.Status.REQUESTED)

    def test_lesson_requests_show_parent_and_age_group_without_private_details(self):
        child = self.create_student(
            "requests.list.child@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=12 * 365),
        )
        self.link(child)
        self.create_badge("IDENTITY", (self.start_at + timedelta(days=2)).date())
        self.create_badge(
            "ENHANCED_DBS",
            (self.start_at + timedelta(days=2)).date(),
        )
        lesson = create_lesson_request(
            requesting_user=self.parent,
            student=child,
            tutor=self.tutor,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=self.start_at + timedelta(days=2),
            duration_minutes=60,
        )
        self.client.force_login(self.tutor_user)
        response = self.client.get(reverse("bookings:lesson_requests"))
        self.assertContains(response, child.first_name)
        self.assertContains(response, "Under 18")
        self.assertContains(response, "Booked by")
        self.assertContains(
            response,
            f'aria-label="Response options for {child.public_name}"',
        )
        self.assertContains(
            response,
            f'aria-label="Accept lesson request from {child.public_name}"',
        )
        self.assertNotContains(response, child.email)
        self.assertNotContains(response, str(child.student_profile.date_of_birth))
        self.assertContains(response, f"£{lesson.amount:.2f}")

    def test_lesson_detail_shows_decline_status_and_reason_to_student_and_parent(self):
        child = self.create_student(
            "decline.detail.child@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=12 * 365),
        )
        self.link(child)
        self.create_badge("IDENTITY", (self.start_at + timedelta(days=2)).date())
        self.create_badge(
            "ENHANCED_DBS",
            (self.start_at + timedelta(days=2)).date(),
        )
        lesson = create_lesson_request(
            requesting_user=self.parent,
            student=child,
            tutor=self.tutor,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=self.start_at + timedelta(days=2),
            duration_minutes=60,
        )
        decline_lesson_request(
            lesson_id=lesson.pk,
            tutor_user=self.tutor_user,
            reason="I am unavailable.",
        )
        url = reverse("bookings:lesson_detail", kwargs={"lesson_id": lesson.pk})
        self.client.force_login(child)
        self.assertContains(self.client.get(url), "I am unavailable.")
        self.client.force_login(self.parent)
        self.assertContains(self.client.get(url), "Declined")
        self.assertContains(self.client.get(url), "I am unavailable.")


class LessonDecisionConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.now_uk = timezone.now().astimezone(UK_TIME_ZONE)
        self.subject = Subject.objects.get(name="Mathematics")
        self.tutor_user = User.objects.create_user(
            email="concurrent.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        self.tutor = self.tutor_user.tutor_profile
        self.tutor.is_published = True
        self.tutor.save(update_fields=("is_published",))
        SubjectOffered.objects.create(
            tutor=self.tutor,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            price_per_hour=Decimal("40.00"),
        )
        self.student = User.objects.create_user(
            email="concurrent.student@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        self.student.student_profile.date_of_birth = (
            timezone.localdate() - timedelta(days=20 * 365)
        )
        self.student.student_profile.save(update_fields=("date_of_birth",))
        base_start = datetime.combine(
            self.now_uk.date() + timedelta(days=2),
            time(10),
            tzinfo=UK_TIME_ZONE,
        )
        self.lessons = [
            create_lesson_request(
                requesting_user=self.student,
                student=self.student,
                tutor=self.tutor,
                subject=self.subject,
                level=TeachingLevel.GCSE,
                start_at=base_start + timedelta(minutes=offset),
                duration_minutes=60,
            )
            for offset in (0, 30)
        ]

    @unittest.skipUnless(
        connection.vendor == "postgresql",
        "Row-lock concurrency behavior requires PostgreSQL.",
    )
    def test_only_one_overlapping_acceptance_succeeds_concurrently(self):
        barrier = Barrier(2)

        def decide(lesson_id):
            from django.db import close_old_connections

            close_old_connections()
            try:
                barrier.wait(timeout=10)
                try:
                    accept_lesson_request(
                        lesson_id=lesson_id,
                        tutor_user=self.tutor_user,
                    )
                except LessonDecisionError:
                    return "blocked"
                return "accepted"
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(
                executor.map(decide, [lesson.pk for lesson in self.lessons]),
            )
        self.assertCountEqual(results, ["accepted", "blocked"])
        self.assertEqual(
            Lesson.objects.filter(status=Lesson.Status.CONFIRMED).count(),
            1,
        )


class LessonChangeTests(LessonFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.lesson = self.service_request()
        accept_lesson_request(
            lesson_id=self.lesson.pk,
            tutor_user=self.tutor_user,
        )
        self.lesson.refresh_from_db()

    def cancel_url(self, lesson=None):
        return reverse(
            "bookings:cancel_lesson",
            kwargs={"lesson_id": (lesson or self.lesson).pk},
        )

    def reschedule_url(self, lesson=None):
        return reverse(
            "bookings:reschedule_lesson",
            kwargs={"lesson_id": (lesson or self.lesson).pk},
        )

    def decision_url(self, proposal, decision):
        return reverse(
            "bookings:decide_reschedule",
            kwargs={"reschedule_id": proposal.pk, "decision": decision},
        )

    def start_after(self, days, hour=10, minute=0):
        return datetime.combine(
            self.now_uk.date() + timedelta(days=days),
            time(hour, minute),
            tzinfo=UK_TIME_ZONE,
        )

    def propose(self, actor=None, new_start=None, lesson=None, reason="A change in plans."):
        return create_reschedule_request(
            lesson_id=(lesson or self.lesson).pk,
            actor=actor or self.student,
            new_start_at=new_start or self.start_at + timedelta(days=1),
            reason=reason,
        )

    def test_reschedule_form_explains_current_lesson_and_proposal_rules(self):
        self.client.force_login(self.student)
        response = self.client.get(self.reschedule_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'aria-label="Breadcrumb"')
        self.assertContains(response, "Current lesson")
        self.assertContains(
            response,
            "The current time remains scheduled until the other participant accepts.",
        )
        self.assertContains(response, "at least")
        self.assertContains(response, 'aria-describedby="id_new_start_at_help"')
        self.assertContains(response, 'aria-describedby="id_reason_help"')

    def test_requested_and_confirmed_lessons_can_be_cancelled_idempotently(self):
        requested = self.service_request(
            start_at=self.start_at + timedelta(days=1),
        )
        cancelled_request = cancel_lesson(
            lesson_id=requested.pk,
            actor=self.tutor_user,
            reason="The tutor is unavailable.",
        )
        self.assertEqual(cancelled_request.status, Lesson.Status.CANCELLED)
        self.assertEqual(cancelled_request.cancelled_by, self.tutor_user)
        self.assertIsNotNone(cancelled_request.cancelled_at)
        self.assertFalse(cancelled_request.cancellation_is_late)
        self.assertFalse(cancelled_request.is_system_cancellation)
        self.assertEqual(
            cancel_lesson(
                lesson_id=requested.pk,
                actor=self.tutor_user,
                reason="Repeated request.",
            ).cancellation_reason,
            "The tutor is unavailable.",
        )

        cancelled_confirmed = cancel_lesson(
            lesson_id=self.lesson.pk,
            actor=self.student,
            reason="I can no longer attend.",
        )
        self.assertEqual(cancelled_confirmed.status, Lesson.Status.CANCELLED)
        self.assertEqual(cancelled_confirmed.cancelled_by, self.student)

    def test_late_cancellation_is_allowed_and_marked(self):
        self.lesson.start_at = timezone.now() + timedelta(hours=12)
        self.lesson.save(update_fields=("start_at",))
        with override_settings(LESSON_NOTICE_PERIOD_HOURS=24):
            cancelled = cancel_lesson(
                lesson_id=self.lesson.pk,
                actor=self.tutor_user,
                reason="Unexpected circumstances.",
            )
        self.assertTrue(cancelled.cancellation_is_late)
        self.assertEqual(cancelled.status, Lesson.Status.CANCELLED)

    def test_cancellation_requires_a_reason_and_refuses_started_or_closed_lessons(self):
        with self.assertRaisesMessage(LessonDecisionError, "reason is required"):
            cancel_lesson(
                lesson_id=self.lesson.pk,
                actor=self.student,
                reason="  ",
            )
        self.lesson.start_at = timezone.now() - timedelta(minutes=1)
        self.lesson.save(update_fields=("start_at",))
        with self.assertRaisesMessage(LessonDecisionError, "after it starts"):
            cancel_lesson(
                lesson_id=self.lesson.pk,
                actor=self.student,
                reason="Too late.",
            )
        self.lesson.status = Lesson.Status.COMPLETED
        self.lesson.save(update_fields=("status",))
        self.lesson.start_at = self.start_at
        self.lesson.save(update_fields=("start_at",))
        with self.assertRaisesMessage(LessonDecisionError, "Only requested"):
            cancel_lesson(
                lesson_id=self.lesson.pk,
                actor=self.student,
                reason="No longer needed.",
            )

    def test_minor_cannot_cancel_and_only_a_current_parent_can_act_for_them(self):
        minor = self.create_student(
            "minor.cancel@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=12 * 365),
        )
        link = self.link(minor)
        self.create_badge("IDENTITY", self.start_at.date())
        self.create_badge("ENHANCED_DBS", self.start_at.date())
        minor_lesson = create_lesson_request(
            requesting_user=self.parent,
            student=minor,
            tutor=self.tutor,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=self.start_at,
            duration_minutes=60,
        )
        with self.assertRaises(LessonNotFound):
            cancel_lesson(
                lesson_id=minor_lesson.pk,
                actor=minor,
                reason="Minor cancellation.",
            )
        with self.assertRaises(LessonNotFound):
            cancel_lesson(
                lesson_id=minor_lesson.pk,
                actor=self.other_parent,
                reason="Unlinked parent.",
            )
        with self.assertRaises(LessonNotFound):
            cancel_lesson(
                lesson_id=minor_lesson.pk,
                actor=self.student,
                reason="Another student.",
            )
        cancel_lesson(
            lesson_id=minor_lesson.pk,
            actor=self.parent,
            reason="Parent cancellation.",
        )
        self.assertEqual(
            Lesson.objects.get(pk=minor_lesson.pk).status,
            Lesson.Status.CANCELLED,
        )

        adult_link = self.link(
            self.student,
            status=ParentLink.Status.APPROVED,
        )
        adult_link.adult_consent_at = timezone.now()
        adult_link.save(update_fields=("adult_consent_at",))
        with self.assertRaises(LessonNotFound):
            cancel_lesson(
                lesson_id=self.lesson.pk,
                actor=self.parent,
                reason="View-only parent.",
            )
        cancel_lesson(
            lesson_id=self.lesson.pk,
            actor=self.student,
            reason="Adult student cancellation.",
        )

    def test_cancellation_page_requires_post_confirmation_and_reason(self):
        self.client.force_login(self.student)
        response = self.client.get(self.cancel_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'aria-label="Breadcrumb"')
        self.assertContains(response, "Lesson summary")
        self.assertContains(response, "Before you cancel")
        self.assertContains(response, "Any pending reschedule requests for this lesson will be closed.")
        self.assertContains(response, "Confirm cancellation")
        self.assertContains(response, "shared with the other lesson participant")
        self.assertContains(response, 'aria-describedby="id_reason_help"')
        response = self.client.post(self.cancel_url(), {"reason": "No longer free."})
        self.assertEqual(response.status_code, 200)
        self.lesson.refresh_from_db()
        self.assertEqual(self.lesson.status, Lesson.Status.CONFIRMED)

        response = self.client.post(
            self.cancel_url(),
            {"confirm": "on", "reason": "No longer free."},
        )
        self.assertRedirects(
            response,
            reverse("bookings:lesson_detail", kwargs={"lesson_id": self.lesson.pk}),
        )
        self.lesson.refresh_from_db()
        self.assertEqual(self.lesson.status, Lesson.Status.CANCELLED)
        repeated_response = self.client.post(
            self.cancel_url(),
            {"confirm": "on", "reason": "No longer free."},
        )
        self.assertRedirects(
            repeated_response,
            reverse("bookings:lesson_detail", kwargs={"lesson_id": self.lesson.pk}),
        )

    def test_reschedule_confirmation_page_shows_proposed_time(self):
        proposal = self.propose(actor=self.student)
        self.client.force_login(self.tutor_user)

        response = self.client.get(self.decision_url(proposal, "accept"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'aria-label="Breadcrumb"')
        self.assertContains(response, "Proposed new time")
        self.assertContains(response, "Accept new time")
        self.assertNotContains(response, "pending reschedule requests")

    def test_reschedule_accept_updates_only_the_time_and_is_repeat_safe(self):
        original_price = self.lesson.price_per_hour
        original_amount = self.lesson.amount
        original_duration = self.lesson.duration_minutes
        proposed_start = self.start_at + timedelta(days=1)
        proposal = self.propose(new_start=proposed_start)
        self.lesson.refresh_from_db()
        self.assertEqual(self.lesson.start_at, self.start_at)
        self.assertEqual(proposal.status, RescheduleRequest.Status.PENDING)
        self.assertEqual(
            self.propose(new_start=proposed_start).pk,
            proposal.pk,
        )
        with self.assertRaisesMessage(LessonDecisionError, "already a pending"):
            self.propose(new_start=self.start_at + timedelta(days=2))

        accepted = decide_reschedule_request(
            reschedule_id=proposal.pk,
            actor=self.tutor_user,
            decision="accept",
        )
        self.assertEqual(accepted.status, RescheduleRequest.Status.ACCEPTED)
        self.lesson.refresh_from_db()
        self.assertEqual(self.lesson.start_at, proposed_start)
        self.assertEqual(self.lesson.price_per_hour, original_price)
        self.assertEqual(self.lesson.amount, original_amount)
        self.assertEqual(self.lesson.duration_minutes, original_duration)
        self.assertEqual(
            decide_reschedule_request(
                reschedule_id=proposal.pk,
                actor=self.tutor_user,
                decision="accept",
            ).status,
            RescheduleRequest.Status.ACCEPTED,
        )

    def test_reschedule_can_be_declined_or_withdrawn_by_the_proposer(self):
        proposal = self.propose(new_start=self.start_at + timedelta(days=1))
        with self.assertRaises(LessonNotFound):
            decide_reschedule_request(
                reschedule_id=proposal.pk,
                actor=self.student,
                decision="accept",
            )
        declined = decide_reschedule_request(
            reschedule_id=proposal.pk,
            actor=self.tutor_user,
            decision="decline",
        )
        self.assertEqual(declined.status, RescheduleRequest.Status.DECLINED)
        self.lesson.refresh_from_db()
        self.assertEqual(self.lesson.start_at, self.start_at)

        tutor_proposal = self.propose(
            actor=self.tutor_user,
            new_start=self.start_at + timedelta(days=2),
        )
        with self.assertRaises(LessonNotFound):
            withdraw_reschedule_request(
                reschedule_id=tutor_proposal.pk,
                actor=self.student,
            )
        withdrawn = withdraw_reschedule_request(
            reschedule_id=tutor_proposal.pk,
            actor=self.tutor_user,
        )
        self.assertEqual(withdrawn.status, RescheduleRequest.Status.WITHDRAWN)
        self.assertEqual(
            withdraw_reschedule_request(
                reschedule_id=tutor_proposal.pk,
                actor=self.tutor_user,
            ).status,
            RescheduleRequest.Status.WITHDRAWN,
        )

    def test_linked_parent_can_propose_a_reschedule_for_a_minor(self):
        minor = self.create_student(
            "reschedule.parent.minor@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=12 * 365),
        )
        self.link(minor)
        self.create_badge("IDENTITY", self.start_at.date() + timedelta(days=2))
        self.create_badge(
            "ENHANCED_DBS",
            self.start_at.date() + timedelta(days=2),
        )
        minor_lesson = create_lesson_request(
            requesting_user=self.parent,
            student=minor,
            tutor=self.tutor,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=self.start_at + timedelta(days=1),
            duration_minutes=60,
        )
        accept_lesson_request(
            lesson_id=minor_lesson.pk,
            tutor_user=self.tutor_user,
        )
        proposal = create_reschedule_request(
            lesson_id=minor_lesson.pk,
            actor=self.parent,
            new_start_at=self.start_at + timedelta(days=2),
            reason="We need a different time.",
        )
        accepted = decide_reschedule_request(
            reschedule_id=proposal.pk,
            actor=self.tutor_user,
            decision="accept",
        )
        self.assertEqual(accepted.status, RescheduleRequest.Status.ACCEPTED)

    def test_cancelling_a_lesson_closes_its_pending_reschedule(self):
        proposal = self.propose(new_start=self.start_at + timedelta(days=1))
        cancel_lesson(
            lesson_id=self.lesson.pk,
            actor=self.student,
            reason="I need to cancel.",
        )
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, RescheduleRequest.Status.CANCELLED)

    def test_reschedule_rechecks_overlaps_at_the_proposed_time(self):
        proposed_start = self.start_at + timedelta(days=2)
        proposal = self.propose(new_start=proposed_start)
        other_student = self.create_student(
            "new.overlap.student@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=20 * 365),
        )
        other_lesson = create_lesson_request(
            requesting_user=other_student,
            student=other_student,
            tutor=self.tutor,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=proposed_start + timedelta(minutes=30),
            duration_minutes=60,
        )
        accept_lesson_request(
            lesson_id=other_lesson.pk,
            tutor_user=self.tutor_user,
        )
        with self.assertRaisesMessage(LessonDecisionError, "overlaps"):
            decide_reschedule_request(
                reschedule_id=proposal.pk,
                actor=self.tutor_user,
                decision="accept",
            )
        self.lesson.refresh_from_db()
        self.assertEqual(self.lesson.start_at, self.start_at)

    def test_reschedule_rechecks_availability_and_dbs_expiry(self):
        proposed_start = self.start_after(3, hour=15)
        proposal = self.propose(new_start=proposed_start)
        AvailabilitySlot.objects.create(
            tutor=self.tutor,
            day=proposed_start.weekday(),
            period=AvailabilityPeriod.MORNING,
        )
        with self.assertRaisesMessage(LessonDecisionError, "not available"):
            decide_reschedule_request(
                reschedule_id=proposal.pk,
                actor=self.tutor_user,
                decision="accept",
            )
        AvailabilitySlot.objects.filter(tutor=self.tutor).delete()

        minor = self.create_student(
            "reschedule.dbs.minor@example.com",
            date_of_birth=timezone.localdate() - timedelta(days=12 * 365),
        )
        self.link(minor)
        future_start = self.start_after(4)
        self.create_badge("IDENTITY", future_start.date())
        self.create_badge("ENHANCED_DBS", future_start.date())
        minor_lesson = create_lesson_request(
            requesting_user=self.parent,
            student=minor,
            tutor=self.tutor,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=self.start_at + timedelta(days=1),
            duration_minutes=60,
        )
        accept_lesson_request(
            lesson_id=minor_lesson.pk,
            tutor_user=self.tutor_user,
        )
        dbs_proposal = create_reschedule_request(
            lesson_id=minor_lesson.pk,
            actor=self.parent,
            new_start_at=future_start,
            reason="Please change the time.",
        )
        dbs = TutorBadge.objects.get(
            tutor=self.tutor,
            badge_type__code="ENHANCED_DBS",
        )
        dbs.expires_on = future_start.date() - timedelta(days=1)
        dbs.save(update_fields=("expires_on",))
        with self.assertRaisesMessage(LessonDecisionError, "safeguarding"):
            decide_reschedule_request(
                reschedule_id=dbs_proposal.pk,
                actor=self.tutor_user,
                decision="accept",
            )

    def test_rescheduling_requires_notice_and_cancelled_statuses_are_refused(self):
        self.lesson.start_at = timezone.now() + timedelta(hours=12)
        self.lesson.save(update_fields=("start_at",))
        with override_settings(LESSON_NOTICE_PERIOD_HOURS=24):
            with self.assertRaisesMessage(LessonDecisionError, "at least"):
                self.propose(new_start=self.start_at + timedelta(days=1))
        self.lesson.status = Lesson.Status.CANCELLED
        self.lesson.save(update_fields=("status",))
        with self.assertRaisesMessage(LessonDecisionError, "Only confirmed"):
            self.propose(new_start=self.start_at + timedelta(days=1))

    def test_badge_revocation_cancels_only_minor_future_lessons_and_emails_neutrally(self):
        identity_type = BadgeType.objects.get(code="IDENTITY")
        dbs_type = BadgeType.objects.get(code="ENHANCED_DBS")
        future_date = self.start_at.date() + timedelta(days=2)
        identity = TutorBadge.objects.create(
            tutor=self.tutor,
            badge_type=identity_type,
            status=TutorBadge.Status.APPROVED,
            expires_on=future_date + timedelta(days=30),
        )
        TutorBadge.objects.create(
            tutor=self.tutor,
            badge_type=dbs_type,
            status=TutorBadge.Status.APPROVED,
            expires_on=future_date + timedelta(days=30),
        )
        minor_students = [
            self.create_student(
                f"badge.loss.minor{index}@example.com",
                date_of_birth=timezone.localdate() - timedelta(days=12 * 365),
            )
            for index in (1, 2)
        ]
        minor_lessons = []
        for index, minor in enumerate(minor_students):
            self.link(minor)
            minor_start = self.start_after(4 + index)
            minor_lesson = create_lesson_request(
                requesting_user=self.parent,
                student=minor,
                tutor=self.tutor,
                subject=self.subject,
                level=TeachingLevel.GCSE,
                start_at=minor_start,
                duration_minutes=60,
            )
            if index == 1:
                accept_lesson_request(
                    lesson_id=minor_lesson.pk,
                    tutor_user=self.tutor_user,
                )
                create_reschedule_request(
                    lesson_id=minor_lesson.pk,
                    actor=self.parent,
                    new_start_at=self.start_after(7),
                    reason="Please move this lesson.",
                )
            minor_lessons.append(minor_lesson)

        adult_lesson = self.lesson
        reviewer = User.objects.create_user(
            email="lesson.badge.reviewer@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            is_staff=True,
        )
        reviewer.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="tutors",
                codename="review_badges",
            )
        )
        self.client.force_login(reviewer)
        expire_url = reverse(
            "admin:tutors_tutorbadge_expire",
            args=(identity.pk,),
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                expire_url,
                {"confirm": "on", "reason": "Revoked by tutor."},
            )
        self.assertEqual(response.status_code, 302)
        for minor_lesson in minor_lessons:
            minor_lesson.refresh_from_db()
            self.assertEqual(minor_lesson.status, Lesson.Status.CANCELLED)
            self.assertTrue(minor_lesson.is_system_cancellation)
            self.assertEqual(
                minor_lesson.cancellation_reason,
                "This lesson can no longer go ahead and has been cancelled.",
            )
        adult_lesson.refresh_from_db()
        self.assertEqual(adult_lesson.status, Lesson.Status.CONFIRMED)
        proposal = RescheduleRequest.objects.get(lesson=minor_lessons[1])
        self.assertEqual(proposal.status, RescheduleRequest.Status.CANCELLED)
        self.assertEqual(len(mail.outbox), 6)
        self.assertCountEqual(
            [message.to[0] for message in mail.outbox],
            [
                self.tutor_user.email,
                self.parent.email,
                minor_students[0].email,
                self.tutor_user.email,
                self.parent.email,
                minor_students[1].email,
            ],
        )
        for message in mail.outbox:
            self.assertEqual(len(message.to), 1)
            self.assertIn("/notifications/", message.body)
            self.assertNotIn("DBS", message.body)
            self.assertNotIn("identity", message.body.lower())
            self.assertNotIn("check", message.body.lower())


class LessonOutcomeTests(LessonFixtureMixin, TestCase):
    def make_confirmed_lesson(self, *, start_at=None, duration=60, student=None):
        student = student or self.student
        return Lesson.objects.create(
            tutor=self.tutor,
            student=student,
            booked_by=student,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=start_at or timezone.now() - timedelta(hours=2),
            duration_minutes=duration,
            price_per_hour=Decimal("40.00"),
            amount=Decimal("40.00"),
            status=Lesson.Status.CONFIRMED,
        )

    def outcome_url(self, lesson):
        return reverse("bookings:lesson_outcome", args=(lesson.pk,))

    def detail_url(self, lesson):
        return reverse("bookings:lesson_detail", args=(lesson.pk,))

    def test_outcome_requires_lesson_end_and_tracks_corrections_for_seven_days(self):
        now = timezone.now()
        lesson = self.make_confirmed_lesson(
            start_at=now - timedelta(minutes=30),
        )
        with patch("bookings.services.timezone.now", return_value=now):
            with self.assertRaisesMessage(LessonDecisionError, "after the lesson ends"):
                record_lesson_outcome(
                    lesson_id=lesson.pk,
                    tutor_user=self.tutor_user,
                    status=Lesson.Status.COMPLETED,
                )

        lesson.start_at = now - timedelta(hours=2)
        lesson.save(update_fields=("start_at",))
        with patch("bookings.services.timezone.now", return_value=now):
            completed = record_lesson_outcome(
                lesson_id=lesson.pk,
                tutor_user=self.tutor_user,
                status=Lesson.Status.COMPLETED,
                progress_notes="Covered algebra.",
                homework="Complete the practice questions.",
            )
        self.assertEqual(completed.status, Lesson.Status.COMPLETED)
        self.assertEqual(completed.outcome_at, now)
        self.assertEqual(completed.outcome_changed_by, self.tutor_user)
        self.assertEqual(completed.outcome_changed_at, now)
        self.assertEqual(completed.notes_updated_at, now)

        correction_time = now + timedelta(days=7)
        with patch(
            "bookings.services.timezone.now",
            return_value=correction_time,
        ):
            corrected = record_lesson_outcome(
                lesson_id=lesson.pk,
                tutor_user=self.tutor_user,
                status=Lesson.Status.NO_SHOW,
            )
        self.assertEqual(corrected.outcome_at, now)
        self.assertEqual(corrected.outcome_changed_at, correction_time)
        self.assertEqual(corrected.status, Lesson.Status.NO_SHOW)
        self.assertEqual(corrected.progress_notes, "")
        self.assertEqual(corrected.homework, "")
        self.assertIsNone(corrected.notes_updated_at)

        with patch(
            "bookings.services.timezone.now",
            return_value=now + timedelta(days=7, seconds=1),
        ):
            with self.assertRaisesMessage(LessonDecisionError, "within seven days"):
                record_lesson_outcome(
                    lesson_id=lesson.pk,
                    tutor_user=self.tutor_user,
                    status=Lesson.Status.COMPLETED,
                )

    def test_outcome_view_is_tutor_only_confirmed_and_requires_confirmation(self):
        lesson = self.make_confirmed_lesson()
        self.client.force_login(self.tutor_user)
        response = self.client.get(self.outcome_url(lesson))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'aria-label="Breadcrumb"')
        self.assertContains(response, "Lesson summary")
        self.assertContains(response, "Who can see the notes?")
        self.assertContains(response, 'aria-describedby="id_status_help"')
        self.assertContains(response, 'aria-describedby="id_progress_notes_help"')
        self.assertContains(response, 'aria-describedby="id_homework_help"')
        response = self.client.post(
            self.outcome_url(lesson),
            {"status": Lesson.Status.COMPLETED},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "This field is required.")
        lesson.refresh_from_db()
        self.assertEqual(lesson.status, Lesson.Status.CONFIRMED)

        response = self.client.post(
            self.outcome_url(lesson),
            {
                "confirm": "on",
                "status": Lesson.Status.NO_SHOW,
                "progress_notes": "Must not be saved.",
            },
        )
        self.assertEqual(response.status_code, 302)
        lesson.refresh_from_db()
        self.assertEqual(lesson.status, Lesson.Status.NO_SHOW)
        self.assertEqual(lesson.progress_notes, "")
        correction_response = self.client.get(self.outcome_url(lesson))
        self.assertContains(correction_response, "Correct lesson outcome")
        self.assertContains(
            correction_response,
            "You can correct a recorded outcome within seven days",
        )

        self.client.force_login(self.student)
        self.assertEqual(self.client.get(self.outcome_url(lesson)).status_code, 404)
        self.client.force_login(self.parent)
        self.assertEqual(self.client.get(self.outcome_url(lesson)).status_code, 404)

    def test_other_tutor_cannot_mark_outcome_and_outcome_is_only_for_confirmed_lessons(self):
        lesson = self.make_confirmed_lesson()
        other_tutor = User.objects.create_user(
            email="outcome.other.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        with self.assertRaises(LessonNotFound):
            record_lesson_outcome(
                lesson_id=lesson.pk,
                tutor_user=other_tutor,
                status=Lesson.Status.COMPLETED,
            )

        lesson.status = Lesson.Status.DECLINED
        lesson.save(update_fields=("status",))
        with self.assertRaisesMessage(LessonDecisionError, "Only an ended confirmed"):
            record_lesson_outcome(
                lesson_id=lesson.pk,
                tutor_user=self.tutor_user,
                status=Lesson.Status.COMPLETED,
            )
        self.client.force_login(other_tutor)
        self.assertEqual(self.client.get(self.outcome_url(lesson)).status_code, 404)

    def test_notes_reject_contact_details_and_excess_length(self):
        lesson = self.make_confirmed_lesson()
        for invalid_text in (
            "Contact learner@example.com",
            "Call 07700 900123",
            "Visit https://example.com",
        ):
            with self.subTest(text=invalid_text):
                with self.assertRaisesMessage(
                    LessonDecisionError,
                    "Do not include email addresses",
                ):
                    record_lesson_outcome(
                        lesson_id=lesson.pk,
                        tutor_user=self.tutor_user,
                        status=Lesson.Status.COMPLETED,
                        homework=invalid_text,
                    )
        with self.assertRaisesMessage(LessonDecisionError, "cannot exceed 2000"):
            record_lesson_outcome(
                lesson_id=lesson.pk,
                tutor_user=self.tutor_user,
                status=Lesson.Status.COMPLETED,
                progress_notes="a" * 2001,
            )

    def test_completed_notes_are_visible_only_to_tutor_student_and_current_parent(self):
        lesson = self.make_confirmed_lesson(
            student=self.student,
        )
        record_lesson_outcome(
            lesson_id=lesson.pk,
            tutor_user=self.tutor_user,
            status=Lesson.Status.COMPLETED,
            progress_notes="Worked on <script>alert(1)</script> fractions.",
            homework="Finish exercises 1 to 4.",
        )
        link = self.link(self.student)
        link.adult_consent_at = timezone.now()
        link.save(update_fields=("adult_consent_at",))

        for user in (self.tutor_user, self.student, self.parent):
            self.client.force_login(user)
            response = self.client.get(self.detail_url(lesson))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Progress notes")
            self.assertContains(response, "&lt;script&gt;")
            self.assertNotContains(response, "<script>alert(1)</script>")
            self.assertContains(response, "Finish exercises 1 to 4.")

        self.client.force_login(self.other_parent)
        self.assertEqual(self.client.get(self.detail_url(lesson)).status_code, 404)
        link.status = ParentLink.Status.ENDED
        link.save(update_fields=("status",))
        self.client.force_login(self.parent)
        self.assertEqual(self.client.get(self.detail_url(lesson)).status_code, 404)

    def test_past_tutor_schedule_marks_confirmed_lessons_needing_outcome(self):
        lesson = self.make_confirmed_lesson()
        self.client.force_login(self.tutor_user)
        response = self.client.get(
            reverse("bookings:my_schedule"),
            {"tab": "past"},
        )
        self.assertContains(response, "Needs outcome")
        self.assertTrue(response.context["page_obj"].object_list[0].needs_outcome)
