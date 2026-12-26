from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Q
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
    LessonOutcomeForm,
    LessonRequestForm,
    LessonScheduleFilterForm,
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
    record_lesson_outcome,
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
            "outcome_changed_by",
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
    lesson_end = lesson.start_at + timedelta(minutes=lesson.duration_minutes)
    can_edit_outcome = (
        request.user.pk == lesson.tutor.user_id
        and (
            (
                lesson.status == Lesson.Status.CONFIRMED
                and lesson_end < now
                and lesson.outcome_at is None
            )
            or (
                lesson.status
                in {Lesson.Status.COMPLETED, Lesson.Status.NO_SHOW}
                and lesson.outcome_at is not None
                and now <= lesson.outcome_at + timedelta(days=7)
            )
        )
    )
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
            "can_edit_outcome": can_edit_outcome,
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
def my_schedule(request):
    if request.user.role == User.Role.TUTOR:
        lessons = Lesson.objects.filter(tutor__user=request.user)
    elif request.user.role == User.Role.STUDENT:
        lessons = Lesson.objects.filter(student=request.user)
    elif request.user.role == User.Role.PARENT:
        children = get_approved_children(request.user).order_by(
            "first_name",
            "last_name",
            "pk",
        )
        lessons = Lesson.objects.filter(student__in=children)
    else:
        raise PermissionDenied

    filter_form = LessonScheduleFilterForm(
        request.GET,
        children=children if request.user.role == User.Role.PARENT else None,
    )
    selected_child = None
    status = None
    if filter_form.is_valid():
        status = filter_form.cleaned_data["status"]
        selected_child = filter_form.cleaned_data.get("child")
        if selected_child is not None:
            lessons = lessons.filter(student=selected_child)

    tab = request.GET.get("tab", "upcoming")
    if tab not in {"upcoming", "past"}:
        tab = "upcoming"

    now = timezone.now()
    lesson_not_ended = Q()
    for duration_minutes in (30, 60, 90, 120, 150, 180):
        lesson_not_ended |= Q(
            duration_minutes=duration_minutes,
            start_at__gt=now - timedelta(minutes=duration_minutes),
        )
    active_lesson = Q(
        status__in=(Lesson.Status.REQUESTED, Lesson.Status.CONFIRMED),
    ) & lesson_not_ended
    if tab == "upcoming":
        lessons = lessons.filter(active_lesson)
    else:
        lessons = lessons.exclude(active_lesson)
    if status:
        lessons = lessons.filter(status=status)

    lessons = lessons.select_related(
        "tutor__user",
        "student",
        "booked_by",
        "subject",
    )
    if tab == "upcoming":
        lessons = lessons.order_by("start_at", "pk")
    else:
        lessons = lessons.order_by("-start_at", "-pk")

    page_obj = Paginator(lessons, 12).get_page(request.GET.get("page"))
    local_dates = {}
    grouped_lessons = []
    for lesson in page_obj.object_list:
        local_start = timezone.localtime(lesson.start_at, UK_TIME_ZONE)
        lesson_end = lesson.start_at + timedelta(
            minutes=lesson.duration_minutes,
        )
        lesson.schedule_date = local_start.date()
        lesson.is_expired_request = (
            lesson.status == Lesson.Status.REQUESTED
            and lesson.start_at <= now
        )
        lesson.needs_outcome = (
            request.user.role == User.Role.TUTOR
            and lesson.status == Lesson.Status.CONFIRMED
            and lesson_end < now
        )
        if lesson.schedule_date not in local_dates:
            local_dates[lesson.schedule_date] = {
                "date": lesson.schedule_date,
                "lessons": [],
            }
            grouped_lessons.append(local_dates[lesson.schedule_date])
        local_dates[lesson.schedule_date]["lessons"].append(lesson)
    page_obj.object_list = list(page_obj.object_list)

    query_params = request.GET.copy()
    query_params.pop("page", None)
    pagination_query = query_params.urlencode()
    tab_urls = {}
    for tab_name in ("upcoming", "past"):
        tab_params = request.GET.copy()
        tab_params.pop("page", None)
        tab_params["tab"] = tab_name
        tab_urls[tab_name] = f"?{tab_params.urlencode()}"

    return render(
        request,
        "bookings/my_lessons.html",
        {
            "filter_form": filter_form,
            "groups": grouped_lessons,
            "page_obj": page_obj,
            "pagination_query": pagination_query,
            "selected_child": selected_child,
            "tab": tab,
            "tab_urls": tab_urls,
        },
    )


my_lessons = my_schedule


@login_required
@require_http_methods(["GET", "POST"])
def lesson_outcome_view(request, lesson_id):
    if request.user.role != User.Role.TUTOR:
        raise Http404
    lesson = get_object_or_404(
        Lesson.objects.select_related("tutor__user", "subject"),
        pk=lesson_id,
        tutor__user=request.user,
    )
    now = timezone.now()
    lesson_end = lesson.start_at + timedelta(minutes=lesson.duration_minutes)
    can_set_outcome = (
        lesson.status == Lesson.Status.CONFIRMED
        and lesson.outcome_at is None
        and lesson_end < now
    )
    can_correct_outcome = (
        lesson.status in {Lesson.Status.COMPLETED, Lesson.Status.NO_SHOW}
        and lesson.outcome_at is not None
        and now <= lesson.outcome_at + timedelta(days=7)
    )
    if not can_set_outcome and not can_correct_outcome:
        raise Http404

    initial_status = (
        lesson.status
        if can_correct_outcome
        else Lesson.Status.COMPLETED
    )
    form = LessonOutcomeForm(
        request.POST if request.method == "POST" else None,
        initial={
            "status": initial_status,
            "progress_notes": lesson.progress_notes,
            "homework": lesson.homework,
        },
    )
    if request.method == "POST" and form.is_valid():
        try:
            record_lesson_outcome(
                lesson_id=lesson.pk,
                tutor_user=request.user,
                status=form.cleaned_data["status"],
                progress_notes=form.cleaned_data["progress_notes"],
                homework=form.cleaned_data["homework"],
            )
        except LessonNotFound:
            raise Http404
        except LessonDecisionError as error:
            form.add_error(None, str(error))
        else:
            messages.success(request, "The lesson outcome has been saved.")
            return redirect("bookings:lesson_detail", lesson_id=lesson.pk)
    return render(
        request,
        "bookings/lesson_outcome_form.html",
        {
            "lesson": lesson,
            "form": form,
            "is_correction": can_correct_outcome,
        },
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
