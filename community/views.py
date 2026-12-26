from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render

from accounts.models import User
from tutors.models import TutorProfile

from .forms import ModerationActionForm, ReportForm
from .services import (
    ModerationActionError,
    ReportSubmissionError,
    hide_tutor_profile,
    report_target_is_allowed,
    restore_account,
    staff_report_queryset,
    submit_report,
    suspend_account,
)


def _require_staff_permission(user, permission):
    if (
        not user.is_active
        or not user.is_staff
        or not user.has_perm(permission)
    ):
        raise PermissionDenied


@login_required
def report_tutor(request, public_id):
    tutor = get_object_or_404(
        TutorProfile.objects.publicly_visible().select_related("user"),
        public_id=public_id,
    )
    if tutor.user_id == request.user.pk:
        raise PermissionDenied
    form = ReportForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            submit_report(
                reporter=request.user,
                target=tutor,
                category=form.cleaned_data["category"],
                details=form.cleaned_data["details"],
            )
        except ReportSubmissionError as error:
            form.add_error(None, str(error))
        else:
            return render(request, "community/report_submitted.html")
    return render(
        request,
        "community/report_form.html",
        {"form": form, "target_name": tutor.user.get_full_name()},
    )


@login_required
def report_person(request, user_id):
    target_user = get_object_or_404(User, pk=user_id)
    if (
        target_user.pk == request.user.pk
        or not report_target_is_allowed(request.user, target_user)
    ):
        raise PermissionDenied
    form = ReportForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            submit_report(
                reporter=request.user,
                target=target_user,
                category=form.cleaned_data["category"],
                details=form.cleaned_data["details"],
            )
        except ReportSubmissionError as error:
            form.add_error(None, str(error))
        else:
            return render(request, "community/report_submitted.html")
    return render(
        request,
        "community/report_form.html",
        {"form": form, "target_name": target_user.get_full_name()},
    )


@login_required
def staff_reports(request):
    _require_staff_permission(request.user, "community.review_reports")
    reports = staff_report_queryset()
    return render(
        request,
        "community/staff_reports.html",
        {"reports": reports},
    )


@login_required
def moderate_tutor_profile(request, profile_id):
    _require_staff_permission(request.user, "community.moderate_accounts")
    profile = get_object_or_404(
        TutorProfile.objects.select_related("user"),
        pk=profile_id,
    )
    form = ModerationActionForm(
        request.POST if request.method == "POST" else None,
    )
    if request.method == "POST" and form.is_valid():
        try:
            hide_tutor_profile(
                profile_id=profile.pk,
                actor=request.user,
                reason=form.cleaned_data["reason"],
            )
        except ModerationActionError as error:
            form.add_error(None, str(error))
        else:
            messages.success(request, "The tutor profile has been hidden.")
            return redirect("community:staff_reports")
    return render(
        request,
        "community/moderation_confirm.html",
        {
            "form": form,
            "target_label": profile.user.get_full_name() or profile.user.email,
            "action_label": "Hide tutor profile",
        },
    )


@login_required
def moderate_account(request, user_id, action):
    _require_staff_permission(request.user, "community.moderate_accounts")
    if action not in {"suspend", "restore"}:
        raise PermissionDenied
    target_user = get_object_or_404(User, pk=user_id)
    form = ModerationActionForm(
        request.POST if request.method == "POST" else None,
    )
    if request.method == "POST" and form.is_valid():
        service = suspend_account if action == "suspend" else restore_account
        try:
            service(
                user_id=target_user.pk,
                actor=request.user,
                reason=form.cleaned_data["reason"],
            )
        except ModerationActionError as error:
            form.add_error(None, str(error))
        else:
            messages.success(
                request,
                "The account has been "
                f"{'suspended' if action == 'suspend' else 'restored'}.",
            )
            return redirect("community:staff_reports")
    return render(
        request,
        "community/moderation_confirm.html",
        {
            "form": form,
            "target_label": target_user.get_full_name() or target_user.email,
            "action_label": (
                "Suspend account" if action == "suspend" else "Restore account"
            ),
        },
    )
