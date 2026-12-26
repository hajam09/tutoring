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

from .forms import (
    ActionConfirmationForm,
    LessonCancellationForm,
    LessonDecisionForm,
    LessonRequestForm,
    RescheduleRequestForm,
)
from .models import Lesson, RescheduleRequest
from .services import (
    LessonDecisionError,
    LessonNotFound,
    LessonRequestError,
    UK_TIME_ZONE,
    accept_lesson_request,
    cancel_lesson as cancel_lesson_service,
    create_reschedule_request,
    create_lesson_request,
    decide_reschedule_request,
    decline_lesson_request,
    get_lesson_actor_side,
    is_minor_on_date,
    lesson_notice_period,
    withdraw_reschedule_request,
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
            "student__student_profile",
            "booked_by",
            "subject",
        ),
        pk=lesson_id,
    )
    can_view = request.user.pk == lesson.student_id
    if request.user.pk == lesson.tutor.user_id:
        can_view = True
    if request.user.role == User.Role.PARENT and not can_view:
        can_view = get_approved_children(request.user).filter(
            pk=lesson.student_id,
        ).exists()
    if not can_view:
        raise Http404

    actor_side = get_lesson_actor_side(lesson, request.user)
    now = timezone.now()
    proposals = list(
        lesson.reschedule_requests.select_related(
            "proposed_by",
            "responded_by",
        ).order_by("-created_at", "-pk")
    )
    for proposal in proposals:
        proposer_side = (
            "tutor"
            if proposal.proposed_by_id == lesson.tutor.user_id
            else "student"
        )
        proposal.can_decide = (
            proposal.status == RescheduleRequest.Status.PENDING
            and actor_side is not None
            and actor_side != proposer_side
        )
        proposal.can_withdraw = (
            proposal.status == RescheduleRequest.Status.PENDING
            and proposal.proposed_by_id == request.user.pk
        )

    return render(
        request,
        "bookings/lesson_detail.html",
        {
            "lesson": lesson,
            "actor_side": actor_side,
            "can_cancel": (
                actor_side is not None
                and lesson.status in {
                    Lesson.Status.REQUESTED,
                    Lesson.Status.CONFIRMED,
                }
                and lesson.start_at > now
            ),
            "can_propose_reschedule": (
                actor_side is not None
                and lesson.status == Lesson.Status.CONFIRMED
                and lesson.start_at - now >= lesson_notice_period()
            ),
            "reschedule_requests": proposals,
        },
    )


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


@login_required
def my_lessons(request):
    if request.user.role == User.Role.TUTOR:
        lessons = Lesson.objects.filter(tutor__user=request.user)
    elif request.user.role == User.Role.STUDENT:
        lessons = Lesson.objects.filter(student=request.user)
    elif request.user.role == User.Role.PARENT:
        lessons = Lesson.objects.filter(
            student__in=get_approved_children(request.user),
        )
    else:
        raise PermissionDenied
    lessons = lessons.select_related(
        "tutor__user",
        "student",
        "booked_by",
        "subject",
    ).order_by("start_at", "pk")
    return render(
        request,
        "bookings/my_lessons.html",
        {"lessons": lessons},
    )


def _get_action_lesson(request, lesson_id):
    lesson = get_object_or_404(
        Lesson.objects.select_related(
            "tutor__user",
            "student__student_profile",
            "booked_by",
            "subject",
        ),
        pk=lesson_id,
    )
    if get_lesson_actor_side(lesson, request.user) is None:
        raise Http404
    return lesson


@login_required
@require_http_methods(["GET", "POST"])
def cancel_lesson_view(request, lesson_id):
    lesson = _get_action_lesson(request, lesson_id)
    repeated_cancellation = (
        lesson.status == Lesson.Status.CANCELLED
        and (
            lesson.cancelled_by_id == request.user.pk
            or lesson.is_system_cancellation
        )
    )
    if repeated_cancellation and request.method == "GET":
        return redirect("bookings:lesson_detail", lesson_id=lesson.pk)
    if not repeated_cancellation and (
        lesson.status not in {
            Lesson.Status.REQUESTED,
            Lesson.Status.CONFIRMED,
        }
        or lesson.start_at <= timezone.now()
    ):
        raise Http404

    form = LessonCancellationForm(
        request.POST if request.method == "POST" else None,
    )
    if request.method == "POST" and form.is_valid():
        try:
            cancel_lesson_service(
                lesson_id=lesson.pk,
                actor=request.user,
                reason=form.cleaned_data["reason"],
            )
        except LessonNotFound:
            raise Http404
        except LessonDecisionError as error:
            form.add_error(None, str(error))
        else:
            messages.success(request, "The lesson has been cancelled.")
            return redirect(
                "bookings:lesson_detail",
                lesson_id=lesson.pk,
            )
    return render(
        request,
        "bookings/lesson_action_confirm.html",
        {
            "lesson": lesson,
            "form": form,
            "action": "cancel",
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def reschedule_lesson_view(request, lesson_id):
    lesson = _get_action_lesson(request, lesson_id)
    if (
        lesson.status != Lesson.Status.CONFIRMED
        or lesson.start_at - timezone.now() < lesson_notice_period()
    ):
        raise Http404

    form = RescheduleRequestForm(
        request.POST if request.method == "POST" else None,
    )
    if request.method == "POST" and form.is_valid():
        try:
            create_reschedule_request(
                lesson_id=lesson.pk,
                actor=request.user,
                new_start_at=form.cleaned_data["new_start_at"],
                reason=form.cleaned_data["reason"],
            )
        except LessonNotFound:
            raise Http404
        except LessonDecisionError as error:
            form.add_error(None, str(error))
        else:
            messages.success(request, "Your reschedule request was sent.")
            return redirect("bookings:lesson_detail", lesson_id=lesson.pk)
    return render(
        request,
        "bookings/reschedule_form.html",
        {
            "lesson": lesson,
            "form": form,
            "notice_hours": (
                lesson_notice_period().total_seconds() / 3600
            ),
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def decide_reschedule_view(request, reschedule_id, decision):
    if decision not in {"accept", "decline"}:
        raise Http404
    proposal = get_object_or_404(
        RescheduleRequest.objects.select_related(
            "lesson__tutor__user",
            "lesson__student__student_profile",
            "lesson__booked_by",
            "lesson__subject",
            "proposed_by",
        ),
        pk=reschedule_id,
    )
    lesson = proposal.lesson
    actor_side = get_lesson_actor_side(lesson, request.user)
    proposer_side = (
        "tutor"
        if proposal.proposed_by_id == lesson.tutor.user_id
        else "student"
    )
    if actor_side is None or actor_side == proposer_side:
        raise Http404
    target_status = (
        RescheduleRequest.Status.ACCEPTED
        if decision == "accept"
        else RescheduleRequest.Status.DECLINED
    )
    repeated_decision = (
        proposal.status == target_status
        and proposal.responded_by_id == request.user.pk
    )
    if (
        proposal.status != RescheduleRequest.Status.PENDING
        and not repeated_decision
    ):
        raise Http404

    form = ActionConfirmationForm(
        request.POST if request.method == "POST" else None,
    )
    if request.method == "POST" and form.is_valid():
        try:
            decide_reschedule_request(
                reschedule_id=proposal.pk,
                actor=request.user,
                decision=decision,
            )
        except LessonNotFound:
            raise Http404
        except LessonDecisionError as error:
            form.add_error(None, str(error))
        else:
            messages.success(
                request,
                "The reschedule request was "
                f"{'accepted' if decision == 'accept' else 'declined'}.",
            )
            return redirect("bookings:lesson_detail", lesson_id=lesson.pk)
    return render(
        request,
        "bookings/lesson_action_confirm.html",
        {
            "lesson": lesson,
            "reschedule_request": proposal,
            "form": form,
            "action": f"reschedule_{decision}",
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def withdraw_reschedule_view(request, reschedule_id):
    proposal = get_object_or_404(
        RescheduleRequest.objects.select_related(
            "lesson__tutor__user",
            "lesson__student__student_profile",
            "lesson__booked_by",
            "lesson__subject",
            "proposed_by",
        ),
        pk=reschedule_id,
    )
    lesson = proposal.lesson
    if (
        proposal.proposed_by_id != request.user.pk
        or get_lesson_actor_side(lesson, request.user) is None
        or proposal.status not in {
            RescheduleRequest.Status.PENDING,
            RescheduleRequest.Status.WITHDRAWN,
        }
    ):
        raise Http404

    form = ActionConfirmationForm(
        request.POST if request.method == "POST" else None,
    )
    if request.method == "POST" and form.is_valid():
        try:
            withdraw_reschedule_request(
                reschedule_id=proposal.pk,
                actor=request.user,
            )
        except LessonNotFound:
            raise Http404
        except LessonDecisionError as error:
            form.add_error(None, str(error))
        else:
            messages.success(request, "The reschedule request was withdrawn.")
            return redirect("bookings:lesson_detail", lesson_id=lesson.pk)
    return render(
        request,
        "bookings/lesson_action_confirm.html",
        {
            "lesson": lesson,
            "reschedule_request": proposal,
            "form": form,
            "action": "reschedule_withdraw",
        },
    )
