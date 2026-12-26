from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import ParentLink
from bookings.models import Lesson
from tutors.models import Subject, TeachingLevel

from .models import PaymentEntry
from .services import (
    PaymentActionError,
    payment_status,
    record_payment,
    record_refund,
    reverse_payment_entry,
)

User = get_user_model()


class PaymentFixtureMixin:
    def setUp(self):
        self.subject = Subject.objects.get(name="Mathematics")
        self.tutor_user = User.objects.create_user(
            email="payment.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        self.student = self.create_student(
            "payment.student@example.com",
            timezone.localdate() - timedelta(days=20 * 365),
        )
        self.parent = User.objects.create_user(
            email="payment.parent@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )

    def create_student(self, email, dob):
        student = User.objects.create_user(
            email=email,
            role=User.Role.STUDENT,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        student.student_profile.date_of_birth = dob
        student.student_profile.save(update_fields=("date_of_birth",))
        return student

    def make_lesson(self, *, student=None, status=Lesson.Status.COMPLETED, offset=0):
        student = student or self.student
        return Lesson.objects.create(
            tutor=self.tutor_user.tutor_profile,
            student=student,
            booked_by=student,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=timezone.now() - timedelta(days=2, hours=offset),
            duration_minutes=60,
            price_per_hour=Decimal("40.00"),
            amount=Decimal("40.00"),
            status=status,
        )


class PaymentLedgerTests(PaymentFixtureMixin, TestCase):
    def test_payment_refund_and_reversals_are_append_only_and_derive_status(self):
        lesson = self.make_lesson()
        self.assertEqual(payment_status(lesson), PaymentEntry.Status.UNPAID)
        with self.assertRaisesMessage(PaymentActionError, "Only paid lessons"):
            record_refund(
                lesson_id=lesson.pk,
                actor=self.tutor_user,
                method=PaymentEntry.Method.CASH,
            )

        paid = record_payment(
            lesson_id=lesson.pk,
            tutor_user=self.tutor_user,
            method=PaymentEntry.Method.BANK_TRANSFER,
            note="Received in person.",
        )
        self.assertEqual(paid.amount, lesson.amount)
        self.assertEqual(paid.type, PaymentEntry.Type.PAID)
        self.assertEqual(payment_status(lesson), PaymentEntry.Status.PAID)
        with self.assertRaisesMessage(PaymentActionError, "not unpaid"):
            record_payment(
                lesson_id=lesson.pk,
                tutor_user=self.tutor_user,
                method=PaymentEntry.Method.CASH,
            )

        with self.assertRaisesMessage(ValidationError, "cannot be edited"):
            paid.save()
        with self.assertRaisesMessage(ValidationError, "cannot be edited"):
            PaymentEntry.objects.filter(pk=paid.pk).update(note="changed")
        with self.assertRaisesMessage(ValidationError, "cannot be deleted"):
            paid.delete()
        with self.assertRaisesMessage(ValidationError, "cannot be deleted"):
            PaymentEntry.objects.filter(pk=paid.pk).delete()

        refunded = record_refund(
            lesson_id=lesson.pk,
            actor=self.tutor_user,
            method=PaymentEntry.Method.BANK_TRANSFER,
            note="Refunded in full.",
        )
        self.assertEqual(refunded.type, PaymentEntry.Type.REFUNDED)
        self.assertEqual(payment_status(lesson), PaymentEntry.Status.REFUNDED)
        with self.assertRaisesMessage(PaymentActionError, "Only paid lessons"):
            record_refund(
                lesson_id=lesson.pk,
                actor=self.tutor_user,
                method=PaymentEntry.Method.CASH,
            )

        reversal = reverse_payment_entry(
            entry_id=refunded.pk,
            actor=self.tutor_user,
            note="Refund was entered in error.",
        )
        self.assertEqual(reversal.type, PaymentEntry.Type.REVERSAL)
        self.assertEqual(reversal.reverses_id, refunded.pk)
        self.assertEqual(payment_status(lesson), PaymentEntry.Status.PAID)
        with self.assertRaisesMessage(PaymentActionError, "already been reversed"):
            reverse_payment_entry(
                entry_id=refunded.pk,
                actor=self.tutor_user,
            )
        with self.assertRaises(PaymentActionError):
            reverse_payment_entry(
                entry_id=reversal.pk,
                actor=self.tutor_user,
            )

        paid_reversal = reverse_payment_entry(
            entry_id=paid.pk,
            actor=self.tutor_user,
        )
        self.assertEqual(payment_status(lesson), PaymentEntry.Status.UNPAID)
        new_paid = record_payment(
            lesson_id=lesson.pk,
            tutor_user=self.tutor_user,
            method=PaymentEntry.Method.OTHER,
        )
        self.assertEqual(payment_status(lesson), PaymentEntry.Status.PAID)
        self.assertEqual(
            PaymentEntry.objects.filter(lesson=lesson).count(),
            5,
        )

    def test_refunds_can_be_recorded_by_staff_admin_and_nonowners_are_refused(self):
        lesson = self.make_lesson()
        paid = record_payment(
            lesson_id=lesson.pk,
            tutor_user=self.tutor_user,
            method=PaymentEntry.Method.CASH,
        )
        admin = User.objects.create_superuser(
            email="payment.admin@example.com",
            password="Valid-password-123",
        )
        refund = record_refund(
            lesson_id=lesson.pk,
            actor=admin,
            method=PaymentEntry.Method.OTHER,
        )
        self.assertEqual(refund.recorded_by, admin)
        self.assertEqual(payment_status(lesson), PaymentEntry.Status.REFUNDED)

        other_tutor = User.objects.create_user(
            email="payment.other.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        with self.assertRaisesMessage(PaymentActionError, "Only the lesson tutor"):
            record_payment(
                lesson_id=lesson.pk,
                tutor_user=other_tutor,
                method=PaymentEntry.Method.CASH,
            )
        with self.assertRaises(PaymentActionError):
            reverse_payment_entry(entry_id=paid.pk, actor=self.parent)

    def test_only_completed_lessons_are_payable_and_paid_completion_cannot_change(self):
        lesson = self.make_lesson(status=Lesson.Status.NO_SHOW)
        with self.assertRaisesMessage(PaymentActionError, "Only completed lessons"):
            record_payment(
                lesson_id=lesson.pk,
                tutor_user=self.tutor_user,
                method=PaymentEntry.Method.CASH,
            )

        lesson.status = Lesson.Status.COMPLETED
        lesson.outcome_at = timezone.now()
        lesson.save(update_fields=("status", "outcome_at"))
        record_payment(
            lesson_id=lesson.pk,
            tutor_user=self.tutor_user,
            method=PaymentEntry.Method.CASH,
        )
        from bookings.services import (
            LessonDecisionError,
            record_lesson_outcome,
        )

        with self.assertRaisesMessage(
            LessonDecisionError,
            "paid lesson cannot be changed",
        ):
            record_lesson_outcome(
                lesson_id=lesson.pk,
                tutor_user=self.tutor_user,
                status=Lesson.Status.NO_SHOW,
            )


class PaymentPageTests(PaymentFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.url = reverse("payments:list")

    def test_tutor_sees_own_completed_lessons_status_history_and_outstanding_total(self):
        unpaid = self.make_lesson()
        paid = self.make_lesson(offset=1)
        record_payment(
            lesson_id=paid.pk,
            tutor_user=self.tutor_user,
            method=PaymentEntry.Method.CASH,
        )
        self.client.force_login(self.tutor_user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["outstanding_total"], unpaid.amount)
        self.assertContains(response, "UNPAID")
        self.assertContains(response, "PAID")
        self.assertContains(response, "Payment history")
        self.assertContains(response, "Record payment")
        self.assertContains(response, "Record refund")

        other_tutor = User.objects.create_user(
            email="payment.hidden.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        hidden = Lesson.objects.create(
            tutor=other_tutor.tutor_profile,
            student=self.student,
            booked_by=self.student,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=timezone.now() - timedelta(days=5),
            duration_minutes=60,
            price_per_hour=Decimal("40.00"),
            amount=Decimal("40.00"),
            status=Lesson.Status.COMPLETED,
        )
        response = self.client.get(self.url)
        ids = [lesson.pk for lesson in response.context["page_obj"]]
        self.assertIn(unpaid.pk, ids)
        self.assertIn(paid.pk, ids)
        self.assertNotIn(hidden.pk, ids)

    def test_adult_student_and_parent_child_scopes(self):
        adult_lesson = self.make_lesson()
        minor = self.create_student(
            "payment.minor@example.com",
            timezone.localdate() - timedelta(days=12 * 365),
        )
        minor_lesson = self.make_lesson(student=minor, offset=1)
        ParentLink.objects.create(
            student=minor,
            parent=self.parent,
            status=ParentLink.Status.APPROVED,
            decided_at=timezone.now(),
        )
        self.client.force_login(self.student)
        student_response = self.client.get(self.url)
        self.assertEqual(
            [lesson.pk for lesson in student_response.context["page_obj"]],
            [adult_lesson.pk],
        )

        self.client.force_login(minor)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.client.force_login(self.parent)
        parent_response = self.client.get(self.url)
        self.assertEqual(
            [lesson.pk for lesson in parent_response.context["page_obj"]],
            [minor_lesson.pk],
        )
        filtered = self.client.get(self.url, {"student": minor.pk})
        self.assertEqual(
            [lesson.pk for lesson in filtered.context["page_obj"]],
            [minor_lesson.pk],
        )
        self.assertEqual(
            self.client.get(self.url, {"student": adult_lesson.student_id}).status_code,
            404,
        )

    def test_post_actions_require_confirmation_and_are_safe_when_repeated(self):
        lesson = self.make_lesson()
        self.client.force_login(self.tutor_user)
        record_url = reverse("payments:record", args=(lesson.pk,))
        data = {"confirm": "on", "method": PaymentEntry.Method.CASH}
        self.assertEqual(self.client.get(record_url).status_code, 405)
        self.client.post(record_url, data)
        self.client.post(record_url, data)
        self.assertEqual(
            PaymentEntry.objects.filter(
                lesson=lesson,
                type=PaymentEntry.Type.PAID,
            ).count(),
            1,
        )
        refund_url = reverse("payments:refund", args=(lesson.pk,))
        self.client.post(refund_url, data)
        self.client.post(refund_url, data)
        self.assertEqual(
            PaymentEntry.objects.filter(
                lesson=lesson,
                type=PaymentEntry.Type.REFUNDED,
            ).count(),
            1,
        )
