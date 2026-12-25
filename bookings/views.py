from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from accounts.models import User
from accounts.permissions import (
    InteractionPermissionDenied,
    can_interact,
    role_required,
)
from accounts.services import get_approved_children
from tutors.models import TutorProfile

from .forms import LessonDecisionForm, LessonRequestForm
from .models import Lesson
from .services import (
    LessonDecisionError,
    LessonNotFound,
    LessonRequestError,
    UK_TIME_ZONE,
    accept_lesson_request,
    create_lesson_request,
    decline_lesson_request,
    is_minor_on_date,
)


def _check_requester_role(user):
    if (
        not user.is_active
        or not user.is_email_verified
    ):
        raise InteractionPermissionDenied
    if user.role == User.Role.STUDENT:
        if not can_interact(user):
            raise InteractionPermissionDenied
        if user.student_profile.is_minor:
            raise PermissionDenied
        return
    if user.role == User.Role.PARENT:
        return
    raise PermissionDenied


@login_required
def request_lesson(request, tutor_public_id):
    _check_requester_role(request.user)
    tutor = get_object_or_404(
        TutorProfile.objects.publicly_visible(),
        public_id=tutor_public_id,
    )
    form = LessonRequestForm(
        request.POST if request.method == "POST" else None,
        tutor=tutor,
        requesting_user=request.user,
    )
    if request.method == "POST" and form.is_valid():
        student = form.get_student()
        try:
            lesson = create_lesson_request(
                requesting_user=request.user,
                student=student,
                tutor=tutor,
                subject=form.cleaned_data["subject"],
                level=form.cleaned_data["level"],
                start_at=form.cleaned_data["start_at"],
                duration_minutes=form.cleaned_data["duration_minutes"],
            )
        except LessonRequestError as error:
            form.add_error(None, str(error))
        else:
            return redirect("bookings:lesson_detail", lesson_id=lesson.pk)
    return render(
        request,
        "bookings/lesson_request_form.html",
        {"form": form, "tutor": tutor},
    )


@login_required
def lesson_detail(request, lesson_id):
    lesson = get_object_or_404(
        Lesson.objects.select_related(
            "tutor__user",
            "student",
            "booked_by",
            "subject",
        ),
        pk=lesson_id,
    )
    can_view = request.user.pk == lesson.student_id
    if request.user.role == User.Role.PARENT and not can_view:
        can_view = get_approved_children(request.user).filter(
            pk=lesson.student_id,
        ).exists()
    if not can_view:
        raise Http404
    return render(request, "bookings/lesson_detail.html", {"lesson": lesson})


@role_required(User.Role.TUTOR)
def lesson_requests(request):
    lessons = (
        Lesson.objects.filter(
            tutor__user=request.user,
            status=Lesson.Status.REQUESTED,
        )
        .select_related("student__student_profile", "booked_by", "subject")
        .order_by("start_at", "pk")
    )
    now = timezone.now()
    for lesson in lessons:
        lesson.is_expired = lesson.start_at <= now
        lesson.student_age_group = (
            "Under 18"
            if is_minor_on_date(
                lesson.student,
                lesson.start_at.astimezone(UK_TIME_ZONE).date(),
            )
            else "Adult"
        )
    return render(
        request,
        "bookings/lesson_requests.html",
        {"lessons": lessons},
    )


@role_required(User.Role.TUTOR)
@require_http_methods(["GET", "POST"])
def respond_to_lesson(request, lesson_id, decision):
    if decision not in {"accept", "decline"}:
        raise Http404
    lesson = get_object_or_404(
        Lesson.objects.select_related("student", "booked_by", "subject"),
        pk=lesson_id,
        tutor__user=request.user,
        status=Lesson.Status.REQUESTED,
    )
    form = LessonDecisionForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            if decision == "accept":
                accept_lesson_request(
                    lesson_id=lesson.pk,
                    tutor_user=request.user,
                )
                messages.success(request, "Lesson request accepted.")
            else:
                decline_lesson_request(
                    lesson_id=lesson.pk,
                    tutor_user=request.user,
                    reason=form.cleaned_data["decline_reason"],
                )
                messages.success(request, "Lesson request declined.")
        except LessonNotFound:
            raise Http404
        except LessonDecisionError as error:
            form.add_error(None, str(error))
        else:
            return redirect("bookings:lesson_requests")
    return render(
        request,
        "bookings/lesson_decision_confirm.html",
        {
            "lesson": lesson,
            "form": form,
            "decision": decision,
        },
    )
