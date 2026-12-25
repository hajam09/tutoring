from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render

from accounts.models import User
from accounts.permissions import InteractionPermissionDenied, can_interact
from accounts.services import get_approved_children
from tutors.models import TutorProfile

from .forms import LessonRequestForm
from .models import Lesson
from .services import LessonRequestError, create_lesson_request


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
