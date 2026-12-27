from datetime import datetime
from decimal import Decimal

import stripe
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_not_required, login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Prefetch
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from accounts.models import User
from accounts.services import get_approved_children
from bookings.models import Lesson

from .forms import (
    PaymentConfirmationForm,
    PaymentEntryActionForm,
    PaymentReversalForm,
)
from .models import PaymentEntry, StripeCheckout
from .services import (
    PaymentActionError,
    create_checkout_session,
    get_payment_receipt,
    payment_status,
    record_payment,
    record_refund,
    render_payment_receipt,
    reverse_payment_entry,
    process_stripe_event,
    request_stripe_refund,
    tutor_monthly_earnings,
    UK_TIME_ZONE,
)


@login_required
def payment_list(request):
    user = request.user
    children = None
    payable_child_ids = set()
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
        payable_child_ids = {
            child.pk
            for child in children
            if child.student_profile.is_minor
        }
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
        .select_related(
            "tutor__user",
            "student__student_profile",
            "booked_by",
            "subject",
        )
        .prefetch_related(
            Prefetch(
                "payment_entries",
                queryset=PaymentEntry.objects.select_related("recorded_by", "reverses"),
            ),
            Prefetch(
                "stripe_checkouts",
                queryset=StripeCheckout.objects.order_by("-created_at", "-pk"),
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
            and not any(
                entry.method == PaymentEntry.Method.STRIPE
                and entry.type == PaymentEntry.Type.PAID
                for entry in lesson.payment_entries.all()
            )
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
        for entry in lesson.payment_entries.all():
            entry.can_download_receipt = (
                entry.type != PaymentEntry.Type.REVERSAL
                and (
                    user.role in {User.Role.STUDENT, User.Role.PARENT, User.Role.ADMIN}
                    or entry.payer_id == user.pk
                    or (
                        entry.payer_id is None
                        and lesson.booked_by_id == user.pk
                    )
                )
            )
        lesson.can_reverse_entry = (
            is_admin
            or (
                user.role == User.Role.TUTOR
                and lesson.tutor.user_id == user.pk
            )
        )
        lesson.is_admin_view = is_admin
        lesson.stripe_refunds = [
            checkout
            for checkout in lesson.stripe_checkouts.all()
            if is_admin and checkout.status == StripeCheckout.Status.PAID
        ]
        lesson.stripe_refund_flags = [
            checkout
            for checkout in lesson.stripe_checkouts.all()
            if is_admin and checkout.refund_required
        ]
        if user.role == User.Role.STUDENT:
            can_pay_online = (
                user.pk == lesson.student_id
                and user.is_active
                and not user.is_suspended
                and user.is_email_verified
                and not user.student_profile.is_minor
            )
        elif user.role == User.Role.PARENT:
            can_pay_online = (
                lesson.student_id in payable_child_ids
                and user.is_active
                and not user.is_suspended
                and user.is_email_verified
                and lesson.student.is_active
                and not lesson.student.is_suspended
                and lesson.student.is_email_verified
            )
        else:
            can_pay_online = False
        lesson.can_pay_online = (
            lesson.payment_status == PaymentEntry.Status.UNPAID
            and can_pay_online
        )

    page_obj = Paginator(lessons, 20).get_page(request.GET.get("page"))
    return render(
        request,
        "payments/payment_list.html",
        {
            "children": children,
            "outstanding_total": outstanding_total,
            "page_obj": page_obj,
            "selected_child": selected_child,
            "is_tutor": user.role == User.Role.TUTOR,
            "method_choices": tuple(
                choice
                for choice in PaymentEntry.Method.choices
                if choice[0] != PaymentEntry.Method.STRIPE
            ),
        },
    )


@login_required
@require_POST
def checkout_lesson(request, lesson_id):
    lesson = get_object_or_404(Lesson, pk=lesson_id)
    form = PaymentConfirmationForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Confirm the payment.")
        return redirect("payments:list")
    try:
        checkout = create_checkout_session(
            lesson_id=lesson.pk,
            actor=request.user,
            success_url=request.build_absolute_uri(reverse("payments:return")),
            cancel_url=request.build_absolute_uri(reverse("payments:return")),
        )
    except PaymentActionError as error:
        if str(error) == "You cannot pay for this lesson.":
            raise Http404
        messages.error(request, str(error))
        return redirect("payments:list")
    return redirect(checkout.session_url)


@login_required
def checkout_return(request):
    return render(request, "payments/checkout_return.html")


@login_required
def receipt_download(request, entry_id):
    try:
        receipt, entry = get_payment_receipt(
            entry_id=entry_id,
            actor=request.user,
        )
    except PaymentActionError:
        raise Http404
    response = HttpResponse(
        render_payment_receipt(receipt, entry),
        content_type="application/pdf",
    )
    response["Content-Disposition"] = (
        f'attachment; filename="{receipt.receipt_number}.pdf"'
    )
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
def tutor_earnings(request):
    if request.user.role != User.Role.TUTOR:
        raise PermissionDenied
    month_value = request.GET.get("month", "")
    if month_value:
        try:
            selected_month = datetime.strptime(month_value, "%Y-%m")
        except ValueError:
            return HttpResponseBadRequest("Use YYYY-MM for the month.")
        if selected_month.strftime("%Y-%m") != month_value:
            return HttpResponseBadRequest("Use YYYY-MM for the month.")
    else:
        selected_month = timezone.localtime(timezone.now(), UK_TIME_ZONE)
    try:
        totals = tutor_monthly_earnings(
            tutor_user=request.user,
            year=selected_month.year,
            month=selected_month.month,
        )
    except PaymentActionError:
        raise Http404
    return render(
        request,
        "payments/earnings.html",
        {
            "month": selected_month.strftime("%Y-%m"),
            "totals": totals,
        },
    )


@csrf_exempt
@login_not_required
@require_POST
def stripe_webhook(request):
    if not settings.STRIPE_WEBHOOK_SECRET:
        return JsonResponse({"error": "Webhook is not configured."}, status=503)
    signature = request.headers.get("Stripe-Signature", "")
    try:
        event = stripe.Webhook.construct_event(
            request.body,
            signature,
            settings.STRIPE_WEBHOOK_SECRET,
        )
    except (ValueError, stripe.SignatureVerificationError):
        return HttpResponseBadRequest("Invalid Stripe webhook.")
    try:
        process_stripe_event(event)
    except PaymentActionError:
        return HttpResponseBadRequest("Stripe event could not be applied.")
    return JsonResponse({"received": True})


@login_required
@require_POST
def stripe_refund_view(request, checkout_id):
    is_staff = (
        request.user.role == User.Role.ADMIN
        and request.user.is_active
        and request.user.is_staff
        and not request.user.is_suspended
    )
    if not is_staff:
        raise Http404
    if not PaymentConfirmationForm(request.POST).is_valid():
        messages.error(request, "Confirm the refund.")
        return redirect("payments:list")
    try:
        request_stripe_refund(checkout_id=checkout_id, actor=request.user)
    except PaymentActionError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, "Stripe refund requested.")
    return redirect("payments:list")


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
