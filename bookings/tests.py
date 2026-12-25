from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase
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

from .models import Lesson
from .services import LessonRequestError, create_lesson_request

User = get_user_model()
UK_TIME_ZONE = ZoneInfo("Europe/London")


class LessonRequestTests(TestCase):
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
        self.assertEqual(self.client.get(self.request_url()).status_code, 200)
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
