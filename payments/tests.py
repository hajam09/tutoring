from datetime import datetime, timedelta, timezone as datetime_timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.test import override_settings

from accounts.models import ParentLink
from bookings.models import Lesson
from tutors.models import Subject, TeachingLevel

from .models import (
    PaymentEntry,
    PaymentReceipt,
    StripeCheckout,
    StripeWebhookEvent,
)
from .services import (
    PaymentActionError,
    create_checkout_session,
    get_payment_receipt,
    payment_status,
    process_stripe_event,
    record_payment,
    record_refund,
    render_payment_receipt,
    reverse_payment_entry,
    request_stripe_refund,
    tutor_monthly_earnings,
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
        self.assertContains(response, "Total outstanding")
        self.assertContains(response, "class=\"card payment-lesson\"")
        self.assertContains(response, "Unpaid")
        self.assertContains(response, "Paid")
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


class StripeCheckoutTests(PaymentFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.lesson = self.make_lesson()
        self.client_api = Mock()
        self.client_api.v1.checkout.sessions.create.return_value = SimpleNamespace(
            id="cs_test_123",
            url="https://checkout.stripe.com/c/pay/cs_test_123",
            expires_at=int((timezone.now() + timedelta(hours=1)).timestamp()),
        )

    def checkout(self, *, lesson=None, actor=None):
        return create_checkout_session(
            lesson_id=(lesson or self.lesson).pk,
            actor=actor or self.student,
            success_url="https://example.test/payments/checkout/return/",
            cancel_url="https://example.test/payments/checkout/return/",
        )

    @patch("payments.services._stripe_client")
    def test_adult_student_can_create_and_reuse_gbp_session_without_personal_data(
        self,
        stripe_client,
    ):
        stripe_client.return_value = self.client_api
        checkout = self.checkout()
        self.assertEqual(checkout.payer, self.student)
        self.assertEqual(checkout.amount, self.lesson.amount)
        self.assertEqual(checkout.currency, "GBP")
        self.assertEqual(checkout.session_id, "cs_test_123")
        self.assertEqual(self.checkout().pk, checkout.pk)
        self.client_api.v1.checkout.sessions.create.assert_called_once()
        params = self.client_api.v1.checkout.sessions.create.call_args.args[0]
        self.assertEqual(params["line_items"][0]["price_data"]["currency"], "gbp")
        self.assertEqual(
            params["line_items"][0]["price_data"]["unit_amount"],
            4000,
        )
        self.assertEqual(params["metadata"], {"lesson_id": str(self.lesson.pk)})
        self.assertNotIn("customer_email", params)
        self.assertNotIn("student", str(params).lower())

    @patch("payments.services._stripe_client")
    def test_parent_can_pay_only_for_a_linked_minor(self, stripe_client):
        stripe_client.return_value = self.client_api
        minor = self.create_student(
            "stripe.minor@example.com",
            timezone.localdate() - timedelta(days=12 * 365),
        )
        lesson = self.make_lesson(student=minor)
        ParentLink.objects.create(
            student=minor,
            parent=self.parent,
            status=ParentLink.Status.APPROVED,
            decided_at=timezone.now(),
        )
        parent_checkout = self.checkout(lesson=lesson, actor=self.parent)
        self.assertEqual(parent_checkout.payer, self.parent)

        other_parent = User.objects.create_user(
            email="stripe.other.parent@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        with self.assertRaisesMessage(PaymentActionError, "cannot pay"):
            self.checkout(lesson=lesson, actor=other_parent)
        with self.assertRaisesMessage(PaymentActionError, "cannot pay"):
            self.checkout(lesson=lesson, actor=minor)

    @patch("payments.services._stripe_client")
    def test_manual_payment_race_is_flagged_and_stripe_payment_is_kept(
        self,
        stripe_client,
    ):
        stripe_client.return_value = self.client_api
        checkout = self.checkout()
        record_payment(
            lesson_id=self.lesson.pk,
            tutor_user=self.tutor_user,
            method=PaymentEntry.Method.CASH,
        )
        event = self.completed_event(checkout, event_id="evt_manual_overlap")
        self.assertTrue(process_stripe_event(event))
        checkout.refresh_from_db()
        self.assertTrue(checkout.refund_required)
        stripe_entry = PaymentEntry.objects.get(method=PaymentEntry.Method.STRIPE)
        self.assertEqual(stripe_entry.type, PaymentEntry.Type.PAID)
        self.assertEqual(
            PaymentEntry.objects.filter(type=PaymentEntry.Type.PAID).count(),
            2,
        )

    @patch("payments.services._stripe_client")
    def test_webhook_checks_amount_and_is_idempotent_and_out_of_order(
        self,
        stripe_client,
    ):
        stripe_client.return_value = self.client_api
        checkout = self.checkout()
        bad_event = self.completed_event(
            checkout,
            event_id="evt_wrong_amount",
            amount_total=3999,
        )
        with self.assertRaisesMessage(PaymentActionError, "amount or currency"):
            process_stripe_event(bad_event)
        self.assertFalse(
            StripeWebhookEvent.objects.filter(event_id="evt_wrong_amount").exists()
        )

        event = self.completed_event(checkout, event_id="evt_paid")
        self.assertTrue(process_stripe_event(event))
        self.assertFalse(process_stripe_event(event))
        failed_event = {
            "id": "evt_late_failure",
            "type": "checkout.session.async_payment_failed",
            "data": {"object": {"id": checkout.session_id}},
        }
        self.assertTrue(process_stripe_event(failed_event))
        checkout.refresh_from_db()
        self.assertEqual(checkout.status, StripeCheckout.Status.PAID)
        self.assertEqual(
            PaymentEntry.objects.filter(method=PaymentEntry.Method.STRIPE).count(),
            1,
        )

    @patch("payments.services._stripe_client")
    def test_staff_refund_is_recorded_only_after_signed_stripe_refund_event(
        self,
        stripe_client,
    ):
        stripe_client.return_value = self.client_api
        checkout = self.checkout()
        self.assertTrue(
            process_stripe_event(
                self.completed_event(checkout, event_id="evt_paid_ref")
            )
        )
        admin = User.objects.create_superuser(
            email="stripe.staff@example.com",
            password="Valid-password-123",
        )
        self.client_api.v1.refunds.create.return_value = SimpleNamespace(
            id="re_test_123",
        )
        pending = request_stripe_refund(checkout_id=checkout.pk, actor=admin)
        self.assertEqual(pending.status, StripeCheckout.Status.REFUND_PENDING)
        params = self.client_api.v1.refunds.create.call_args.args[0]
        self.assertEqual(params["amount"], 4000)
        self.assertEqual(params["metadata"], {"lesson_id": str(self.lesson.pk)})
        refund_event = {
            "id": "evt_refund_success",
            "type": "refund.updated",
            "data": {
                "object": {
                    "id": "re_test_123",
                    "status": "succeeded",
                    "amount": 4000,
                    "currency": "gbp",
                    "payment_intent": "pi_test_123",
                }
            },
        }
        self.assertTrue(process_stripe_event(refund_event))
        checkout.refresh_from_db()
        self.assertEqual(checkout.status, StripeCheckout.Status.REFUNDED)
        self.assertEqual(
            PaymentEntry.objects.filter(type=PaymentEntry.Type.REFUNDED).count(),
            1,
        )
        stripe_paid = PaymentEntry.objects.get(type=PaymentEntry.Type.PAID)
        with self.assertRaisesMessage(PaymentActionError, "cannot be reversed"):
            reverse_payment_entry(entry_id=stripe_paid.pk, actor=admin)

    def completed_event(self, checkout, *, event_id, amount_total=4000):
        return {
            "id": event_id,
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": checkout.session_id,
                    "payment_status": "paid",
                    "amount_total": amount_total,
                    "currency": "gbp",
                    "payment_intent": "pi_test_123",
                }
            },
        }

    @override_settings(STRIPE_WEBHOOK_SECRET="whsec_test")
    @patch("payments.views.stripe.Webhook.construct_event")
    def test_webhook_signature_is_required(self, construct_event):
        from django.test import Client

        construct_event.side_effect = ValueError("bad signature")
        response = Client().post(
            reverse("payments:stripe_webhook"),
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="invalid",
        )
        self.assertEqual(response.status_code, 400)


class PaymentReceiptTests(PaymentFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.lesson = self.make_lesson()

    def test_receipt_is_stable_pdf_and_private_to_permitted_people(self):
        entry = record_payment(
            lesson_id=self.lesson.pk,
            tutor_user=self.tutor_user,
            method=PaymentEntry.Method.BANK_TRANSFER,
        )
        receipt, loaded_entry = get_payment_receipt(
            entry_id=entry.pk,
            actor=self.student,
        )
        same_receipt, _ = get_payment_receipt(
            entry_id=entry.pk,
            actor=self.student,
        )
        self.assertEqual(receipt.pk, same_receipt.pk)
        self.assertEqual(receipt.receipt_number, same_receipt.receipt_number)
        self.assertTrue(render_payment_receipt(receipt, loaded_entry).startswith(b"%PDF"))
        with self.assertRaisesMessage(ValidationError, "cannot be edited"):
            receipt.save()

        receipt_url = reverse("payments:receipt", args=(entry.pk,))
        self.client.force_login(self.student)
        response = self.client.get(receipt_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertEqual(response["Cache-Control"], "private, no-store")

        self.client.force_login(self.tutor_user)
        self.assertEqual(self.client.get(receipt_url).status_code, 404)
        with self.assertRaisesMessage(PaymentActionError, "Receipt not found"):
            get_payment_receipt(entry_id=entry.pk, actor=self.tutor_user)
        with self.assertRaisesMessage(PaymentActionError, "Receipt not found"):
            get_payment_receipt(entry_id=entry.pk, actor=self.parent)
        admin = User.objects.create_superuser(
            email="receipt.admin@example.com",
            password="Valid-password-123",
        )
        self.assertEqual(
            get_payment_receipt(entry_id=entry.pk, actor=admin)[0].pk,
            receipt.pk,
        )
        self.client.force_login(admin)
        self.assertEqual(self.client.get(receipt_url).status_code, 200)

    def test_parent_access_to_receipt_requires_current_approved_link(self):
        minor = self.create_student(
            "receipt.minor@example.com",
            timezone.localdate() - timedelta(days=12 * 365),
        )
        lesson = self.make_lesson(student=minor)
        link = ParentLink.objects.create(
            student=minor,
            parent=self.parent,
            status=ParentLink.Status.APPROVED,
            decided_at=timezone.now(),
        )
        entry = record_payment(
            lesson_id=lesson.pk,
            tutor_user=self.tutor_user,
            method=PaymentEntry.Method.CASH,
        )
        self.assertEqual(
            get_payment_receipt(entry_id=entry.pk, actor=self.parent)[1].pk,
            entry.pk,
        )
        link.status = ParentLink.Status.ENDED
        link.ended_at = timezone.now()
        link.save(update_fields=("status", "ended_at", "updated_at"))
        with self.assertRaisesMessage(PaymentActionError, "Receipt not found"):
            get_payment_receipt(entry_id=entry.pk, actor=self.parent)

class TutorEarningsTests(PaymentFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.lesson = self.make_lesson()

    def test_tutor_earnings_page_uses_uk_current_month(self):
        self.client.force_login(self.tutor_user)
        response = self.client.get(
            reverse("payments:earnings"),
            {"month": "2025-03"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Earnings for 2025-03")
        self.assertContains(response, "Total outstanding")
        self.assertEqual(
            self.client.get(
                reverse("payments:earnings"),
                {"month": "2025-3"},
            ).status_code,
            400,
        )

    def create_entry_at(self, *, lesson, entry_type, method, instant, checkout=None):
        with patch("django.utils.timezone.now", return_value=instant):
            return PaymentEntry.objects.create(
                lesson=lesson,
                type=entry_type,
                amount=lesson.amount,
                method=method,
                recorded_by=self.tutor_user,
                payer=self.student,
                stripe_checkout=checkout,
                stripe_object_id=(
                    f"pi-{instant.timestamp()}"
                    if method == PaymentEntry.Method.STRIPE
                    else None
                ),
            )

    def test_earnings_use_uk_month_boundaries_and_decimal_totals_flatly(self):
        stripe_lesson = self.make_lesson(offset=1)
        april_lesson = self.make_lesson(offset=2)
        self.make_lesson(offset=3)
        stripe_checkout = StripeCheckout.objects.create(
            lesson=stripe_lesson,
            payer=self.student,
            amount=stripe_lesson.amount,
            status=StripeCheckout.Status.PAID,
            payment_intent_id="pi_earnings",
        )
        self.create_entry_at(
            lesson=self.lesson,
            entry_type=PaymentEntry.Type.PAID,
            method=PaymentEntry.Method.CASH,
            instant=datetime(2025, 3, 1, 0, 30, tzinfo=datetime_timezone.utc),
        )
        self.create_entry_at(
            lesson=stripe_lesson,
            entry_type=PaymentEntry.Type.PAID,
            method=PaymentEntry.Method.STRIPE,
            instant=datetime(2025, 3, 30, 22, 30, tzinfo=datetime_timezone.utc),
            checkout=stripe_checkout,
        )
        self.create_entry_at(
            lesson=stripe_lesson,
            entry_type=PaymentEntry.Type.REFUNDED,
            method=PaymentEntry.Method.STRIPE,
            instant=datetime(2025, 3, 30, 22, 45, tzinfo=datetime_timezone.utc),
            checkout=stripe_checkout,
        )
        self.create_entry_at(
            lesson=april_lesson,
            entry_type=PaymentEntry.Type.PAID,
            method=PaymentEntry.Method.BANK_TRANSFER,
            instant=datetime(2025, 3, 31, 23, 30, tzinfo=datetime_timezone.utc),
        )

        with self.assertNumQueries(3):
            totals = tutor_monthly_earnings(
                tutor_user=self.tutor_user,
                year=2025,
                month=3,
            )
        self.assertEqual(totals["manual"]["received"], Decimal("40.00"))
        self.assertEqual(totals["stripe"]["received"], Decimal("40.00"))
        self.assertEqual(totals["stripe"]["refunded"], Decimal("40.00"))
        self.assertEqual(totals["total"]["net"], Decimal("40.00"))
        self.assertEqual(totals["outstanding_total"], Decimal("40.00"))
