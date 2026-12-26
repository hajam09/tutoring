from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Prefetch
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from accounts.models import User
from accounts.services import get_approved_children
from bookings.models import Lesson

from .forms import PaymentEntryActionForm, PaymentReversalForm
from .models import PaymentEntry
from .services import (
    PaymentActionError,
    payment_status,
    record_payment,
    record_refund,
    reverse_payment_entry,
)


@login_required
def payment_list(request):
    user = request.user
    children = None
    is_admin = (
        user.role == User.Role.ADMIN
        and user.is_active
        and (user.is_staff or user.is_superuser)
    )
    if is_admin:
        lessons = Lesson.objects.filter(status=Lesson.Status.COMPLETED)
    elif user.role == User.Role.TUTOR:
        lessons = Lesson.objects.filter(tutor__user=user)
    elif user.role == User.Role.STUDENT:
        if user.student_profile.is_minor:
            raise PermissionDenied
        lessons = Lesson.objects.filter(student=user)
    elif user.role == User.Role.PARENT:
        children = get_approved_children(user).order_by(
            "first_name",
            "last_name",
            "pk",
        )
        lessons = Lesson.objects.filter(student__in=children)
    else:
        raise PermissionDenied

    selected_child = None
    if children is not None and request.GET.get("student"):
        try:
            selected_child = children.get(pk=request.GET["student"])
        except (User.DoesNotExist, ValueError, TypeError):
            raise Http404
        lessons = lessons.filter(student=selected_child)

    lessons = list(
        lessons.filter(status=Lesson.Status.COMPLETED)
        .select_related("tutor__user", "student", "booked_by", "subject")
        .prefetch_related(
            Prefetch(
                "payment_entries",
                queryset=PaymentEntry.objects.select_related("recorded_by", "reverses"),
            ),
        )
        .order_by("-start_at", "-pk")
    )
    outstanding_total = Decimal("0.00")
    for lesson in lessons:
        lesson.payment_status = payment_status(
            lesson,
            lesson.payment_entries.all(),
        )
        if lesson.payment_status == PaymentEntry.Status.UNPAID:
            outstanding_total += lesson.amount
        lesson.can_record_payment = (
            not is_admin
            and user.role == User.Role.TUTOR
            and lesson.tutor.user_id == user.pk
            and lesson.payment_status == PaymentEntry.Status.UNPAID
        )
        lesson.can_refund = (
            (
                is_admin
                or (
                    user.role == User.Role.TUTOR
                    and lesson.tutor.user_id == user.pk
                )
            )
            and lesson.payment_status == PaymentEntry.Status.PAID
        )
        reversed_entry_ids = {
            entry.reverses_id
            for entry in lesson.payment_entries.all()
            if entry.type == PaymentEntry.Type.REVERSAL
        }
        lesson.reversible_entries = [
            entry
            for entry in lesson.payment_entries.all()
            if entry.type in {
                PaymentEntry.Type.PAID,
                PaymentEntry.Type.REFUNDED,
            }
            and entry.pk not in reversed_entry_ids
        ]
        lesson.reversible_entry_ids = {
            entry.pk for entry in lesson.reversible_entries
        }
        lesson.can_reverse_entry = (
            is_admin
            or (
                user.role == User.Role.TUTOR
                and lesson.tutor.user_id == user.pk
            )
        )
        lesson.is_admin_view = is_admin

    page_obj = Paginator(lessons, 20).get_page(request.GET.get("page"))
    return render(
        request,
        "payments/payment_list.html",
        {
            "children": children,
            "outstanding_total": outstanding_total,
            "page_obj": page_obj,
            "selected_child": selected_child,
            "method_choices": PaymentEntry.Method.choices,
        },
    )


def _get_tutor_lesson(request, lesson_id):
    if request.user.role != User.Role.TUTOR:
        raise Http404
    return get_object_or_404(
        Lesson.objects.select_related("tutor__user", "student", "subject"),
        pk=lesson_id,
        tutor__user=request.user,
        status=Lesson.Status.COMPLETED,
    )


@login_required
@require_POST
def record_payment_view(request, lesson_id):
    lesson = _get_tutor_lesson(request, lesson_id)
    form = PaymentEntryActionForm(request.POST)
    if form.is_valid():
        try:
            record_payment(
                lesson_id=lesson.pk,
                tutor_user=request.user,
                method=form.cleaned_data["method"],
                note=form.cleaned_data["note"],
            )
        except PaymentActionError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, "Payment recorded.")
    else:
        messages.error(request, "Confirm the action and choose a valid method.")
    return redirect("payments:list")


@login_required
@require_POST
def refund_payment_view(request, lesson_id):
    is_admin = (
        request.user.role == User.Role.ADMIN
        and request.user.is_staff
        and request.user.is_active
    )
    if is_admin:
        lesson = get_object_or_404(
            Lesson.objects.filter(status=Lesson.Status.COMPLETED),
            pk=lesson_id,
        )
    else:
        lesson = _get_tutor_lesson(request, lesson_id)
    form = PaymentEntryActionForm(request.POST)
    if form.is_valid():
        try:
            record_refund(
                lesson_id=lesson.pk,
                actor=request.user,
                method=form.cleaned_data["method"],
                note=form.cleaned_data["note"],
            )
        except PaymentActionError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, "Refund recorded.")
    else:
        messages.error(request, "Confirm the action and choose a valid method.")
    return redirect("payments:list")


@login_required
@require_POST
def reverse_payment_view(request, entry_id):
    if request.user.role not in {User.Role.TUTOR, User.Role.ADMIN}:
        raise Http404
    form = PaymentReversalForm(request.POST)
    if form.is_valid():
        try:
            reverse_payment_entry(
                entry_id=entry_id,
                actor=request.user,
                note=form.cleaned_data["note"],
            )
        except PaymentActionError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, "Payment entry reversed.")
    else:
        messages.error(request, "Confirm the action.")
    return redirect("payments:list")
