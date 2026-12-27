from datetime import datetime
from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import stripe
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from bookings.models import Lesson
from accounts.permissions import can_interact
from accounts.services import get_approved_children

from .models import (
    PaymentEntry,
    PaymentReceipt,
    StripeCheckout,
    StripeWebhookEvent,
)

User = get_user_model()


class PaymentActionError(Exception):
    pass


UK_TIME_ZONE = ZoneInfo("Europe/London")


def _notify_payment_event(lesson, notification_type, event_key):
    from notifications.services import lesson_event_recipients, notify_users

    notify_users(
        recipients=lesson_event_recipients(lesson),
        notification_type=notification_type,
        safe_link=reverse("bookings:lesson_detail", args=(lesson.pk,)),
        dedupe_key=event_key,
    )


def payment_status(lesson, entries=None):
    if lesson.status != Lesson.Status.COMPLETED:
        return None
    if entries is None:
        entries = lesson.payment_entries.all()
    entries = list(entries)
    effects = {}
    balance = Decimal("0.00")
    effective_refunds = 0
    for entry in entries:
        if entry.type == PaymentEntry.Type.PAID:
            effect = entry.amount
        elif entry.type == PaymentEntry.Type.REFUNDED:
            effect = -entry.amount
            effective_refunds += 1
        else:
            reversed_effect = effects.get(entry.reverses_id, Decimal("0.00"))
            effect = -reversed_effect
            if reversed_effect < 0:
                effective_refunds -= 1
        effects[entry.pk] = effect
        balance += effect
    if balance >= lesson.amount:
        return PaymentEntry.Type.PAID
    if balance <= 0 and effective_refunds:
        return PaymentEntry.Type.REFUNDED
    return PaymentEntry.Status.UNPAID


def _lock_completed_lesson(lesson_id):
    lesson = (
        Lesson.objects.select_for_update()
        .select_related("tutor__user", "student", "booked_by", "subject")
        .filter(pk=lesson_id)
        .first()
    )
    if lesson is None:
        raise PaymentActionError("Lesson not found.")
    if lesson.status != Lesson.Status.COMPLETED:
        raise PaymentActionError("Only completed lessons are payable.")
    return lesson


def _entries_for_update(lesson):
    return list(
        PaymentEntry.objects.select_for_update()
        .filter(lesson=lesson)
        .select_related("reverses")
        .order_by("created_at", "pk")
    )


def _validate_method(method):
    if method not in PaymentEntry.Method.values:
        raise PaymentActionError("Choose a valid payment method.")


def _validate_note(note):
    note = (note or "").strip()
    if len(note) > 500:
        raise PaymentActionError("The note cannot exceed 500 characters.")
    return note


def record_payment(*, lesson_id, tutor_user, method, note=""):
    if tutor_user.role != User.Role.TUTOR or not tutor_user.is_active:
        raise PaymentActionError("Only the tutor can record a payment.")
    _validate_method(method)
    note = _validate_note(note)
    with transaction.atomic():
        lesson = _lock_completed_lesson(lesson_id)
        if lesson.tutor.user_id != tutor_user.pk:
            raise PaymentActionError("Only the lesson tutor can record payment.")
        entries = _entries_for_update(lesson)
        if payment_status(lesson, entries) != PaymentEntry.Status.UNPAID:
            raise PaymentActionError("This lesson is not unpaid.")
        entry = PaymentEntry.objects.create(
            lesson=lesson,
            type=PaymentEntry.Type.PAID,
            amount=lesson.amount,
            method=method,
            note=note,
            recorded_by=tutor_user,
            payer=lesson.booked_by,
        )
        from notifications.models import Notification

        _notify_payment_event(
            lesson,
            Notification.Type.PAYMENT_RECEIVED,
            f"payment-entry:{entry.pk}:recorded",
        )
        return entry


def record_refund(*, lesson_id, actor, method, note=""):
    is_tutor = (
        actor.role == User.Role.TUTOR
        and actor.is_active
    )
    is_admin = (
        actor.role == User.Role.ADMIN
        and actor.is_active
        and (actor.is_staff or actor.is_superuser)
    )
    if not is_tutor and not is_admin:
        raise PaymentActionError("Only the tutor or an admin can record refunds.")
    _validate_method(method)
    note = _validate_note(note)
    with transaction.atomic():
        lesson = _lock_completed_lesson(lesson_id)
        if is_tutor and lesson.tutor.user_id != actor.pk:
            raise PaymentActionError("Only the lesson tutor can record a refund.")
        entries = _entries_for_update(lesson)
        if payment_status(lesson, entries) != PaymentEntry.Status.PAID:
            raise PaymentActionError("Only paid lessons can be refunded.")
        if any(entry.method == PaymentEntry.Method.STRIPE for entry in entries):
            raise PaymentActionError("Stripe payments must be refunded through Stripe.")
        entry = PaymentEntry.objects.create(
            lesson=lesson,
            type=PaymentEntry.Type.REFUNDED,
            amount=lesson.amount,
            method=method,
            note=note,
            recorded_by=actor,
            payer=lesson.booked_by,
        )
        from notifications.models import Notification

        _notify_payment_event(
            lesson,
            Notification.Type.PAYMENT_REFUNDED,
            f"payment-entry:{entry.pk}:recorded",
        )
        return entry


def reverse_payment_entry(*, entry_id, actor, note=""):
    is_tutor = (
        actor.role == User.Role.TUTOR
        and actor.is_active
    )
    is_admin = (
        actor.role == User.Role.ADMIN
        and actor.is_active
        and (actor.is_staff or actor.is_superuser)
    )
    if not is_tutor and not is_admin:
        raise PaymentActionError("Only the tutor or an admin can reverse an entry.")
    note = _validate_note(note)
    with transaction.atomic():
        target = (
            PaymentEntry.objects.select_related("lesson")
            .filter(pk=entry_id)
            .first()
        )
        if target is None or target.type == PaymentEntry.Type.REVERSAL:
            raise PaymentActionError("This payment entry cannot be reversed.")
        if target.method == PaymentEntry.Method.STRIPE:
            raise PaymentActionError("Stripe payment entries cannot be reversed.")
        lesson = _lock_completed_lesson(target.lesson_id)
        if is_tutor and lesson.tutor.user_id != actor.pk:
            raise PaymentActionError("Only the lesson tutor can reverse an entry.")
        entries = _entries_for_update(lesson)
        target = next(
            (entry for entry in entries if entry.pk == entry_id),
            None,
        )
        if target is None:
            raise PaymentActionError("This payment entry cannot be reversed.")
        if any(entry.reverses_id == target.pk for entry in entries):
            raise PaymentActionError("This payment entry has already been reversed.")
        try:
            return PaymentEntry.objects.create(
                lesson=lesson,
                type=PaymentEntry.Type.REVERSAL,
                amount=target.amount,
                method=target.method,
                note=note,
                recorded_by=actor,
                reverses=target,
                payer=target.payer,
            )
        except IntegrityError as error:
            raise PaymentActionError(
                "This payment entry has already been reversed."
            ) from error


def _stripe_client():
    if not settings.STRIPE_SECRET_KEY:
        raise PaymentActionError("Stripe is not configured.")
    if not settings.STRIPE_SECRET_KEY.startswith(("sk_test_", "rk_test_")):
        raise PaymentActionError("Stripe test mode is required.")
    return stripe.StripeClient(settings.STRIPE_SECRET_KEY)


def _amount_in_minor_units(amount):
    return int((amount * 100).quantize(Decimal("1")))


def _may_pay_for_lesson(actor, lesson):
    if (
        not actor.is_active
        or actor.is_suspended
        or not can_interact(actor)
        or not lesson.student.is_active
        or lesson.student.is_suspended
        or not can_interact(lesson.student)
    ):
        return False
    if actor.pk == lesson.student_id and actor.role == User.Role.STUDENT:
        return not actor.student_profile.is_minor
    if actor.role != User.Role.PARENT or lesson.student.role != User.Role.STUDENT:
        return False
    if not lesson.student.student_profile.is_minor:
        return False
    return get_approved_children(actor).filter(pk=lesson.student_id).exists()


def create_checkout_session(*, lesson_id, actor, success_url, cancel_url):
    with transaction.atomic():
        lesson = (
            Lesson.objects.select_for_update()
            .select_related("student__student_profile", "tutor__user", "subject")
            .filter(pk=lesson_id)
            .first()
        )
        if lesson is None or not _may_pay_for_lesson(actor, lesson):
            raise PaymentActionError("You cannot pay for this lesson.")
        if lesson.status != Lesson.Status.COMPLETED:
            raise PaymentActionError("Only completed lessons can be paid.")
        entries = _entries_for_update(lesson)
        if payment_status(lesson, entries) != PaymentEntry.Status.UNPAID:
            raise PaymentActionError("This lesson is not unpaid.")

        open_checkout = (
            StripeCheckout.objects.select_for_update()
            .filter(lesson=lesson, status=StripeCheckout.Status.OPEN)
            .first()
        )
        if open_checkout and open_checkout.session_url:
            return open_checkout

        checkout = StripeCheckout.objects.create(
            lesson=lesson,
            payer=actor,
            amount=lesson.amount,
        )
        try:
            session = _stripe_client().v1.checkout.sessions.create(
                {
                    "mode": "payment",
                    "client_reference_id": str(lesson.pk),
                    "line_items": [
                        {
                            "price_data": {
                                "currency": "gbp",
                                "unit_amount": _amount_in_minor_units(lesson.amount),
                                "product_data": {"name": "Tutoring lesson"},
                            },
                            "quantity": 1,
                        },
                    ],
                    "metadata": {"lesson_id": str(lesson.pk)},
                    "payment_intent_data": {
                        "metadata": {"lesson_id": str(lesson.pk)},
                    },
                    "success_url": success_url,
                    "cancel_url": cancel_url,
                },
                {"idempotency_key": f"lesson-checkout-{checkout.pk}"},
            )
        except stripe.StripeError as error:
            raise PaymentActionError(
                "Stripe could not create a payment session."
            ) from error
        checkout.session_id = session.id
        checkout.session_url = session.url
        if not checkout.session_url.startswith("https://checkout.stripe.com/"):
            raise PaymentActionError("Stripe returned an invalid checkout URL.")
        checkout.session_expires_at = timezone.datetime.fromtimestamp(
            session.expires_at,
            tz=timezone.get_current_timezone(),
        )
        checkout.save(
            update_fields=(
                "session_id",
                "session_url",
                "session_expires_at",
                "updated_at",
            )
        )
        return checkout


def _event_value(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    getter = getattr(obj, "get", None)
    if getter:
        return getter(key, default)
    return getattr(obj, key, default)


def _find_checkout_for_event(event_type, obj):
    session_id = (
        _event_value(obj, "id")
        if event_type.startswith("checkout.session.")
        else None
    )
    payment_intent = _event_value(obj, "payment_intent")
    if isinstance(payment_intent, dict):
        payment_intent = payment_intent.get("id")
    query = StripeCheckout.objects.select_for_update()
    if session_id:
        return query.filter(session_id=session_id).first()
    if payment_intent:
        return query.filter(payment_intent_id=payment_intent).first()
    return None


def _mark_checkout_paid(checkout, obj):
    amount_total = _event_value(obj, "amount_total")
    currency = (_event_value(obj, "currency", "") or "").upper()
    if (
        amount_total != _amount_in_minor_units(checkout.amount)
        or currency != "GBP"
        or checkout.currency != "GBP"
    ):
        raise PaymentActionError("Stripe payment amount or currency did not match.")

    intent = _event_value(obj, "payment_intent")
    if isinstance(intent, dict):
        intent = intent.get("id")
    if not intent:
        raise PaymentActionError("Stripe payment reference is missing.")
    if checkout.status in {
        StripeCheckout.Status.PAID,
        StripeCheckout.Status.REFUND_PENDING,
        StripeCheckout.Status.REFUNDED,
    }:
        return
    checkout.payment_intent_id = intent
    checkout.refund_required = (
        payment_status(
            checkout.lesson,
            _entries_for_update(checkout.lesson),
        )
        == PaymentEntry.Status.PAID
    )
    checkout.status = StripeCheckout.Status.PAID
    checkout.session_url = ""
    checkout.save(
        update_fields=(
            "payment_intent_id",
            "refund_required",
            "status",
            "session_url",
            "updated_at",
        )
    )
    entry, created = PaymentEntry.objects.get_or_create(
        method=PaymentEntry.Method.STRIPE,
        stripe_object_id=checkout.payment_intent_id or checkout.session_id,
        defaults={
            "lesson": checkout.lesson,
            "type": PaymentEntry.Type.PAID,
            "amount": checkout.amount,
            "recorded_by": checkout.payer or checkout.lesson.tutor.user,
            "payer": checkout.payer,
            "stripe_checkout": checkout,
        },
    )
    if created:
        from notifications.models import Notification

        _notify_payment_event(
            checkout.lesson,
            Notification.Type.PAYMENT_RECEIVED,
            f"payment-entry:{entry.pk}:recorded",
        )


def _mark_stripe_refund(checkout, refund):
    refund_id = _event_value(refund, "id")
    if not refund_id or _event_value(refund, "status") != "succeeded":
        return
    currency = (_event_value(refund, "currency", "") or "").upper()
    if (
        _event_value(refund, "amount") != _amount_in_minor_units(checkout.amount)
        or currency != "GBP"
    ):
        raise PaymentActionError("Stripe refund amount did not match.")
    intent = _event_value(refund, "payment_intent")
    if isinstance(intent, dict):
        intent = intent.get("id")
    if not intent or intent != checkout.payment_intent_id:
        raise PaymentActionError("Stripe refund did not match the payment.")
    paid_entry = PaymentEntry.objects.filter(
        stripe_checkout=checkout,
        type=PaymentEntry.Type.PAID,
        method=PaymentEntry.Method.STRIPE,
    ).first()
    if paid_entry is None:
        raise PaymentActionError("Stripe refund arrived before its payment.")
    checkout.status = StripeCheckout.Status.REFUNDED
    checkout.refund_id = refund_id
    checkout.refund_required = False
    checkout.save(
        update_fields=("status", "refund_id", "refund_required", "updated_at")
    )
    entry, created = PaymentEntry.objects.get_or_create(
        method=PaymentEntry.Method.STRIPE,
        stripe_object_id=refund_id,
        defaults={
            "lesson": checkout.lesson,
            "type": PaymentEntry.Type.REFUNDED,
            "amount": checkout.amount,
            "recorded_by": checkout.payer or checkout.lesson.tutor.user,
            "payer": checkout.payer,
            "stripe_checkout": checkout,
        },
    )
    if created:
        from notifications.models import Notification

        _notify_payment_event(
            checkout.lesson,
            Notification.Type.PAYMENT_REFUNDED,
            f"payment-entry:{entry.pk}:recorded",
        )


def process_stripe_event(event):
    event_id = _event_value(event, "id")
    event_type = _event_value(event, "type", "")
    obj = _event_value(_event_value(event, "data", {}), "object", {})
    if not event_id or not event_type:
        raise PaymentActionError("Stripe event is incomplete.")

    try:
        with transaction.atomic():
            StripeWebhookEvent.objects.create(
                event_id=event_id,
                event_type=event_type,
            )
            checkout = _find_checkout_for_event(event_type, obj)
            if checkout is None:
                return False
            if event_type in {
                "checkout.session.completed",
                "checkout.session.async_payment_succeeded",
            }:
                if _event_value(obj, "payment_status") == "paid":
                    _mark_checkout_paid(checkout, obj)
                elif event_type.endswith("async_payment_succeeded"):
                    _mark_checkout_paid(checkout, obj)
            elif event_type in {
                "checkout.session.async_payment_failed",
                "checkout.session.expired",
            }:
                if checkout.status == StripeCheckout.Status.OPEN:
                    checkout.status = StripeCheckout.Status.FAILED
                    checkout.session_url = ""
                    checkout.save(
                        update_fields=("status", "session_url", "updated_at")
                    )
            elif event_type == "refund.updated":
                _mark_stripe_refund(checkout, obj)
            elif event_type == "charge.refunded":
                refunds = _event_value(_event_value(obj, "refunds", {}), "data", [])
                for refund in refunds:
                    _mark_stripe_refund(checkout, refund)
            return True
    except IntegrityError:
        if StripeWebhookEvent.objects.filter(event_id=event_id).exists():
            return False
        raise


def request_stripe_refund(*, checkout_id, actor):
    if (
        actor.role != User.Role.ADMIN
        or not actor.is_active
        or not actor.is_staff
        or actor.is_suspended
    ):
        raise PaymentActionError("Only staff can refund Stripe payments.")
    stripe_client = _stripe_client()

    with transaction.atomic():
        checkout = (
            StripeCheckout.objects.select_for_update()
            .select_related("lesson")
            .filter(pk=checkout_id)
            .first()
        )
        if checkout is None:
            raise PaymentActionError("Stripe payment not found.")
        if checkout.status == StripeCheckout.Status.REFUND_PENDING:
            return checkout
        if checkout.status != StripeCheckout.Status.PAID:
            raise PaymentActionError("Only paid Stripe payments can be refunded.")
        if not PaymentEntry.objects.filter(
            stripe_checkout=checkout,
            type=PaymentEntry.Type.PAID,
            method=PaymentEntry.Method.STRIPE,
        ).exists():
            raise PaymentActionError("Stripe payment not found.")
        checkout.status = StripeCheckout.Status.REFUND_PENDING
        checkout.save(update_fields=("status", "updated_at"))

    try:
        refund = stripe_client.v1.refunds.create(
            {
                "payment_intent": checkout.payment_intent_id,
                "amount": _amount_in_minor_units(checkout.amount),
                "metadata": {"lesson_id": str(checkout.lesson_id)},
            },
            {"idempotency_key": f"lesson-refund-{checkout.pk}"},
        )
    except stripe.StripeError as error:
        with transaction.atomic():
            locked_checkout = StripeCheckout.objects.select_for_update().get(
                pk=checkout.pk
            )
            if locked_checkout.status == StripeCheckout.Status.REFUND_PENDING:
                locked_checkout.status = StripeCheckout.Status.PAID
                locked_checkout.save(update_fields=("status", "updated_at"))
        raise PaymentActionError("Stripe could not process the refund.") from error

    with transaction.atomic():
        locked_checkout = StripeCheckout.objects.select_for_update().get(pk=checkout.pk)
        locked_checkout.refund_id = refund.id
        locked_checkout.save(update_fields=("refund_id", "updated_at"))
        return locked_checkout


def get_payment_receipt(*, entry_id, actor):
    entry = (
        PaymentEntry.objects.select_related(
            "lesson__student",
            "lesson__booked_by",
            "lesson__tutor__user",
            "lesson__subject",
            "stripe_checkout",
        )
        .filter(pk=entry_id)
        .first()
    )
    if entry is None or entry.type == PaymentEntry.Type.REVERSAL:
        raise PaymentActionError("Receipt not found.")
    if not actor.is_active or actor.is_suspended:
        raise PaymentActionError("Receipt not found.")

    is_staff = (
        actor.role == User.Role.ADMIN
        and (actor.is_staff or actor.is_superuser)
    )
    is_payer = (
        entry.payer_id == actor.pk
        or (
            entry.payer_id is None
            and entry.lesson.booked_by_id == actor.pk
        )
    )
    is_student = entry.lesson.student_id == actor.pk
    is_parent = (
        actor.role == User.Role.PARENT
        and get_approved_children(actor)
        .filter(pk=entry.lesson.student_id)
        .exists()
    )
    if not (is_staff or is_payer or is_student or is_parent):
        raise PaymentActionError("Receipt not found.")

    receipt, _ = PaymentReceipt.objects.get_or_create(entry=entry)
    return receipt, entry


def render_payment_receipt(receipt, entry):
    output = BytesIO()
    document = SimpleDocTemplate(output, pagesize=A4)
    styles = getSampleStyleSheet()
    lesson_time = timezone.localtime(entry.lesson.start_at, UK_TIME_ZONE)
    paid_time = timezone.localtime(entry.created_at, UK_TIME_ZONE)
    title = (
        "Refund receipt"
        if entry.type == PaymentEntry.Type.REFUNDED
        else "Payment receipt"
    )
    amount_label = (
        "Refunded amount"
        if entry.type == PaymentEntry.Type.REFUNDED
        else "Amount received"
    )
    story = [
        Paragraph(title, styles["Title"]),
        Spacer(1, 12),
        Paragraph(f"Receipt number: {escape(receipt.receipt_number)}", styles["BodyText"]),
        Paragraph(
            f"Receipt date: {paid_time.strftime('%d %B %Y').lstrip('0')}",
            styles["BodyText"],
        ),
        Spacer(1, 12),
    ]
    rows = [
        ["Lesson date", lesson_time.strftime("%d %B %Y").lstrip("0")],
        ["Subject", entry.lesson.subject.name],
        [amount_label, f"GBP £{entry.amount:.2f}"],
        ["Method", entry.get_method_display()],
    ]
    table = Table(
        [[escape(str(label)), escape(str(value))] for label, value in rows],
        colWidths=(130, 340),
    )
    table.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, "#cccccc"),
                ("BACKGROUND", (0, 0), (0, -1), "#f1f3f5"),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("PADDING", (0, 0), (-1, -1), 8),
            ]
        )
    )
    story.append(table)
    document.build(story)
    return output.getvalue()


def tutor_monthly_earnings(*, tutor_user, year, month):
    if (
        tutor_user.role != User.Role.TUTOR
        or not tutor_user.is_active
        or tutor_user.is_suspended
    ):
        raise PaymentActionError("Only active tutors can view earnings.")
    if not 1 <= month <= 12 or not 1 <= year <= 9998:
        raise PaymentActionError("Choose a valid month.")
    next_year, next_month = (
        (year + 1, 1) if month == 12 else (year, month + 1)
    )
    start = datetime(year, month, 1, tzinfo=UK_TIME_ZONE)
    end = datetime(next_year, next_month, 1, tzinfo=UK_TIME_ZONE)

    entries = list(
        PaymentEntry.objects.filter(
            lesson__tutor__user=tutor_user,
            created_at__gte=start,
            created_at__lt=end,
        )
        .select_related("lesson", "reverses")
        .order_by("created_at", "pk")
    )
    totals = {
        category: {
            "received": Decimal("0.00"),
            "refunded": Decimal("0.00"),
        }
        for category in ("stripe", "manual")
    }
    for entry in entries:
        target = entry.reverses if entry.type == PaymentEntry.Type.REVERSAL else entry
        category = (
            "stripe"
            if target.method == PaymentEntry.Method.STRIPE
            else "manual"
        )
        if target.type == PaymentEntry.Type.PAID:
            bucket = "received"
        elif target.type == PaymentEntry.Type.REFUNDED:
            bucket = "refunded"
        else:
            continue
        sign = -1 if entry.type == PaymentEntry.Type.REVERSAL else 1
        totals[category][bucket] += entry.amount * sign

    totals["total"] = {
        key: totals["stripe"][key] + totals["manual"][key]
        for key in ("received", "refunded")
    }
    for category in ("stripe", "manual", "total"):
        totals[category]["net"] = (
            totals[category]["received"] - totals[category]["refunded"]
        )

    completed_lessons = (
        Lesson.objects.filter(
            tutor__user=tutor_user,
            status=Lesson.Status.COMPLETED,
        )
        .prefetch_related(
            "payment_entries",
        )
    )
    outstanding_total = Decimal("0.00")
    for lesson in completed_lessons:
        if payment_status(lesson, lesson.payment_entries.all()) == PaymentEntry.Status.UNPAID:
            outstanding_total += lesson.amount
    return {**totals, "outstanding_total": outstanding_total}
