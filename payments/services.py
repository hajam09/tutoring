from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

from bookings.models import Lesson

from .models import PaymentEntry

User = get_user_model()


class PaymentActionError(Exception):
    pass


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
        return PaymentEntry.objects.create(
            lesson=lesson,
            type=PaymentEntry.Type.PAID,
            amount=lesson.amount,
            method=method,
            note=note,
            recorded_by=tutor_user,
        )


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
        return PaymentEntry.objects.create(
            lesson=lesson,
            type=PaymentEntry.Type.REFUNDED,
            amount=lesson.amount,
            method=method,
            note=note,
            recorded_by=actor,
        )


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
            )
        except IntegrityError as error:
            raise PaymentActionError(
                "This payment entry has already been reversed."
            ) from error
