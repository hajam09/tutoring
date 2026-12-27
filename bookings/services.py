from datetime import date, datetime, time, timedelta, timezone as datetime_timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from accounts.models import ParentLink, StudentProfile
from accounts.permissions import can_interact
from accounts.services import get_approved_children
from tutors.models import (
    AVAILABILITY_PERIOD_TIME_RANGES,
    AvailabilityPeriod,
    AvailabilitySlot,
    SubjectOffered,
    TutorProfile,
    TutorBadge,
    validate_public_tutor_text,
)
from tutors.services import has_valid_badge, valid_badges_queryset

from .models import Lesson, RescheduleRequest

User = get_user_model()
UK_TIME_ZONE = ZoneInfo("Europe/London")
MAX_REQUEST_DAYS_AHEAD = 90
MAX_PENDING_REQUESTS = 10
SYSTEM_CANCELLATION_REASON = (
    "This lesson can no longer go ahead and has been cancelled."
)
AVAILABLE_PERIOD_TIMES = {
    period: tuple(
        time.fromisoformat(clock)
        for clock in AVAILABILITY_PERIOD_TIME_RANGES[period].split("-")
    )
    for period in AvailabilityPeriod
}


def _notify_lesson_event(
    lesson,
    notification_type,
    event_key,
    *,
    exclude=(),
):
    from notifications.services import lesson_event_recipients, notify_users

    notify_users(
        recipients=lesson_event_recipients(lesson, exclude=exclude),
        notification_type=notification_type,
        safe_link=reverse("bookings:lesson_detail", args=(lesson.pk,)),
        dedupe_key=event_key,
    )


class LessonRequestError(Exception):
    pass


class LessonDecisionError(Exception):
    pass


class LessonNotFound(Exception):
    pass


def is_minor_on_date(student, on_date):
    date_of_birth = student.student_profile.date_of_birth
    if date_of_birth is None:
        return True
    try:
        birthday = date(
            on_date.year,
            date_of_birth.month,
            date_of_birth.day,
        )
    except ValueError:
        birthday = date(on_date.year, 3, 1)
    age = on_date.year - date_of_birth.year - (on_date < birthday)
    return age < 18


def _as_uk_datetime(start_at):
    if not isinstance(start_at, datetime):
        raise LessonRequestError("Enter a valid lesson date and time.")
    if timezone.is_naive(start_at):
        start_at = start_at.replace(tzinfo=UK_TIME_ZONE)
    else:
        start_at = start_at.astimezone(UK_TIME_ZONE)
    local_naive = start_at.replace(tzinfo=None)
    if (
        local_naive.replace(tzinfo=UK_TIME_ZONE)
        .astimezone(datetime_timezone.utc)
        .astimezone(UK_TIME_ZONE)
        .replace(tzinfo=None)
        != local_naive
    ):
        raise LessonRequestError("Choose a valid UK local time.")
    return start_at


def _periods_overlapped(start_local, duration_minutes):
    end_local = start_local + timedelta(minutes=duration_minutes)
    periods = []
    for period, (period_start, period_end) in AVAILABLE_PERIOD_TIMES.items():
        period_start_at = datetime.combine(
            start_local.date(),
            period_start,
            tzinfo=UK_TIME_ZONE,
        )
        period_end_at = datetime.combine(
            start_local.date(),
            period_end,
            tzinfo=UK_TIME_ZONE,
        )
        if start_local < period_end_at and end_local > period_start_at:
            periods.append(period)
    return periods


def _validate_requester(requesting_user, student):
    if (
        not requesting_user.is_active
        or not requesting_user.is_email_verified
        or not student.is_active
        or not student.is_email_verified
        or student.role != User.Role.STUDENT
        or not can_interact(student)
    ):
        raise LessonRequestError("You are not allowed to request this lesson.")

    student_is_minor_now = student.student_profile.is_minor
    if requesting_user.pk == student.pk:
        if requesting_user.role != User.Role.STUDENT or student_is_minor_now:
            raise LessonRequestError(
                "Only an adult student can request a lesson for themselves."
            )
        return

    if (
        requesting_user.role != User.Role.PARENT
        or not student_is_minor_now
        or not get_approved_children(requesting_user)
        .filter(pk=student.pk)
        .exists()
    ):
        raise LessonRequestError(
            "You can request lessons only for your approved minor children."
        )


def _validate_safeguarding(tutor, student, lesson_date):
    if is_minor_on_date(student, lesson_date):
        for code in ("IDENTITY", "ENHANCED_DBS"):
            if not has_valid_badge(tutor, code, as_of=lesson_date):
                raise LessonRequestError(
                    "This tutor does not meet the safeguarding requirements "
                    "for a student under 18 on the lesson date."
                )


def lesson_notice_period():
    return timedelta(
        hours=getattr(settings, "LESSON_NOTICE_PERIOD_HOURS", 24),
    )


def _validate_lesson_start(start_at, duration_minutes):
    if duration_minutes not in (30, 60, 90, 120, 150, 180):
        raise LessonRequestError(
            "Choose a duration from 30 to 180 minutes in 30-minute steps."
        )

    start_local = _as_uk_datetime(start_at)
    now_uk = timezone.now().astimezone(UK_TIME_ZONE)
    if start_local <= now_uk:
        raise LessonRequestError("The lesson must be in the future.")
    if start_local > now_uk + timedelta(days=MAX_REQUEST_DAYS_AHEAD):
        raise LessonRequestError(
            "Lessons can be requested no more than 90 days ahead."
        )

    end_local = start_local + timedelta(minutes=duration_minutes)
    if (
        start_local.date() != end_local.date()
        or start_local.time().replace(tzinfo=None) < time(6)
        or end_local.time().replace(tzinfo=None) > time(21)
    ):
        raise LessonRequestError(
            "Lessons must take place between 06:00 and 21:00 UK time."
        )
    return start_local


def _validate_availability(tutor, start_local, duration_minutes):
    existing_slots = list(
        AvailabilitySlot.objects.filter(tutor=tutor).values_list(
            "day",
            "period",
        )
    )
    if not existing_slots:
        return

    available_slots = set(existing_slots)
    weekday = start_local.weekday()
    if any(
        (weekday, period) not in available_slots
        for period in _periods_overlapped(start_local, duration_minutes)
    ):
        raise LessonRequestError(
            "The tutor is not available for the full lesson period."
        )


def _validate_reason(reason, label):
    reason = (reason or "").strip()
    if not reason:
        raise LessonDecisionError(f"{label} is required.")
    if len(reason) > 500:
        raise LessonDecisionError(f"{label} cannot exceed 500 characters.")
    try:
        validate_public_tutor_text(reason)
    except ValidationError as error:
        raise LessonDecisionError(
            "Do not include email addresses, phone numbers or links."
        ) from error
    return reason


def create_lesson_request(
    *,
    requesting_user,
    student,
    tutor,
    subject,
    level,
    start_at,
    duration_minutes,
):
    try:
        with transaction.atomic():
            locked_student = User.objects.select_for_update().get(pk=student.pk)
            _validate_requester(requesting_user, locked_student)
            start_local = _validate_lesson_start(start_at, duration_minutes)

            tutor = (
                TutorProfile.objects.publicly_visible()
                .select_for_update()
                .filter(pk=tutor.pk)
                .first()
            )
            if tutor is None:
                raise LessonRequestError("This tutor is not available.")

            offer = (
                SubjectOffered.objects.select_for_update()
                .filter(tutor=tutor, subject=subject, level=level)
                .first()
            )
            if offer is None:
                raise LessonRequestError(
                    "This tutor does not offer that subject at that level."
                )

            lesson_date = start_local.date()
            _validate_safeguarding(tutor, locked_student, lesson_date)
            _validate_availability(tutor, start_local, duration_minutes)

            if Lesson.objects.filter(
                student=locked_student,
                status=Lesson.Status.REQUESTED,
            ).count() >= MAX_PENDING_REQUESTS:
                raise LessonRequestError(
                    "You already have 10 pending lesson requests."
                )

            amount = (
                offer.price_per_hour * Decimal(duration_minutes) / Decimal(60)
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            try:
                with transaction.atomic():
                    lesson = Lesson.objects.create(
                        tutor=tutor,
                        student=locked_student,
                        booked_by=requesting_user,
                        subject=offer.subject,
                        level=offer.level,
                        start_at=start_local,
                        duration_minutes=duration_minutes,
                        price_per_hour=offer.price_per_hour,
                        amount=amount,
                        status=Lesson.Status.REQUESTED,
                    )
                    from notifications.models import Notification

                    _notify_lesson_event(
                        lesson,
                        Notification.Type.LESSON_REQUESTED,
                        f"lesson:{lesson.pk}:requested",
                    )
                    return lesson
            except IntegrityError as error:
                raise LessonRequestError(
                    "A lesson request already exists for this time."
                ) from error
    except User.DoesNotExist as error:
        raise LessonRequestError("The selected student is unavailable.") from error


def _lesson_snapshot(lesson_id, tutor_user):
    lesson = (
        Lesson.objects.select_related("tutor", "student")
        .filter(pk=lesson_id, tutor__user_id=tutor_user.pk)
        .first()
    )
    if lesson is None:
        raise LessonNotFound
    return lesson


def _lock_lesson_participants(snapshot):
    tutor = (
        TutorProfile.objects.select_for_update(of=("self",))
        .select_related("user")
        .get(pk=snapshot.tutor_id)
    )
    student_profile = (
        StudentProfile.objects.select_for_update(of=("self",))
        .select_related("user")
        .get(user_id=snapshot.student_id)
    )
    lesson = (
        Lesson.objects.select_for_update(of=("self",))
        .select_related("tutor__user", "student", "booked_by")
        .get(pk=snapshot.pk)
    )
    return tutor, student_profile, lesson


def _check_lesson_owner(lesson, tutor_user):
    if lesson.tutor.user_id != tutor_user.pk:
        raise LessonNotFound


def _validate_lesson_can_be_confirmed(
    tutor,
    student,
    booked_by,
    lesson,
    start_at=None,
):
    now = timezone.now()
    start_at = start_at or lesson.start_at
    if start_at <= now:
        raise LessonDecisionError(
            "This request has expired because its start time passed."
        )
    if (
        not tutor.user.is_active
        or not tutor.user.is_email_verified
        or not student.is_active
        or not student.is_email_verified
    ):
        raise LessonDecisionError(
            "Both the tutor and student accounts must be active and verified."
        )
    if not can_interact(student):
        raise LessonDecisionError("The student is not currently allowed to interact.")
    if not TutorProfile.objects.publicly_visible().filter(pk=tutor.pk).exists():
        raise LessonDecisionError("This tutor profile is no longer publicly visible.")

    try:
        start_local = _validate_lesson_start(
            start_at,
            lesson.duration_minutes,
        )
    except LessonRequestError as error:
        raise LessonDecisionError(str(error)) from error

    if booked_by.role == User.Role.PARENT:
        ParentLink.objects.select_for_update().filter(
            student=student,
            parent=booked_by,
            status=ParentLink.Status.APPROVED,
        ).first()
    try:
        _validate_requester(booked_by, student)
    except LessonRequestError as error:
        raise LessonDecisionError(
            "The original booker is no longer allowed to book for this student."
        ) from error

    if not SubjectOffered.objects.filter(
        tutor=tutor,
        subject=lesson.subject,
        level=lesson.level,
    ).exists():
        raise LessonDecisionError(
            "This tutor no longer offers this subject at this level."
        )

    lesson_date = start_local.date()
    try:
        _validate_safeguarding(tutor, student, lesson_date)
    except LessonRequestError as error:
        raise LessonDecisionError(str(error)) from error

    try:
        _validate_availability(
            tutor,
            start_local,
            lesson.duration_minutes,
        )
    except LessonRequestError as error:
        raise LessonDecisionError(str(error)) from error

    lesson_end = start_at + timedelta(minutes=lesson.duration_minutes)
    overlapping = (
        Lesson.objects.filter(status=Lesson.Status.CONFIRMED)
        .exclude(pk=lesson.pk)
        .filter(
            start_at__lt=lesson_end,
            start_at__gte=start_at - timedelta(minutes=180),
        )
        .filter(Q(tutor_id=tutor.pk) | Q(student_id=student.pk))
    )
    for confirmed in overlapping.only("start_at", "duration_minutes"):
        confirmed_end = confirmed.start_at + timedelta(
            minutes=confirmed.duration_minutes,
        )
        if (
            confirmed.start_at
            < lesson_end
            and confirmed_end > start_at
        ):
            raise LessonDecisionError(
                "This lesson overlaps another confirmed lesson."
            )


def accept_lesson_request(*, lesson_id, tutor_user):
    snapshot = _lesson_snapshot(lesson_id, tutor_user)
    with transaction.atomic():
        tutor, student_profile, lesson = _lock_lesson_participants(snapshot)
        _check_lesson_owner(lesson, tutor_user)
        if lesson.status != Lesson.Status.REQUESTED:
            raise LessonDecisionError(
                "Only a requested lesson can be accepted."
            )
        student = student_profile.user
        _validate_lesson_can_be_confirmed(
            tutor,
            student,
            lesson.booked_by,
            lesson,
        )
        lesson.status = Lesson.Status.CONFIRMED
        lesson.responded_at = timezone.now()
        lesson.decline_reason = ""
        lesson.save(
            update_fields=(
                "status",
                "responded_at",
                "decline_reason",
                "updated_at",
            ),
        )
        from notifications.models import Notification

        _notify_lesson_event(
            lesson,
            Notification.Type.LESSON_DECIDED,
            f"lesson:{lesson.pk}:decision:confirmed",
            exclude=(tutor_user,),
        )
        return lesson


def decline_lesson_request(*, lesson_id, tutor_user, reason=""):
    snapshot = _lesson_snapshot(lesson_id, tutor_user)
    with transaction.atomic():
        _, _, lesson = _lock_lesson_participants(snapshot)
        _check_lesson_owner(lesson, tutor_user)
        if lesson.status != Lesson.Status.REQUESTED:
            raise LessonDecisionError(
                "Only a requested lesson can be declined."
            )
        reason = reason.strip()
        if len(reason) > 500:
            raise LessonDecisionError("The decline reason cannot exceed 500 characters.")
        try:
            validate_public_tutor_text(reason)
        except ValidationError as error:
            raise LessonDecisionError(
                "Do not include email addresses, phone numbers or links."
            ) from error
        lesson.status = Lesson.Status.DECLINED
        lesson.responded_at = timezone.now()
        lesson.decline_reason = reason
        lesson.save(
            update_fields=(
                "status",
                "responded_at",
                "decline_reason",
                "updated_at",
            ),
        )
        from notifications.models import Notification

        _notify_lesson_event(
            lesson,
            Notification.Type.LESSON_DECIDED,
            f"lesson:{lesson.pk}:decision:declined",
            exclude=(tutor_user,),
        )
        return lesson


def record_lesson_outcome(
    *,
    lesson_id,
    tutor_user,
    status,
    progress_notes="",
    homework="",
):
    if tutor_user.role != User.Role.TUTOR or not tutor_user.is_active:
        raise LessonNotFound
    if status not in {Lesson.Status.COMPLETED, Lesson.Status.NO_SHOW}:
        raise LessonDecisionError("Choose a valid lesson outcome.")

    progress_notes = progress_notes.strip()
    homework = homework.strip()
    for value, label in (
        (progress_notes, "Progress notes"),
        (homework, "Homework"),
    ):
        if len(value) > 2000:
            raise LessonDecisionError(f"{label} cannot exceed 2000 characters.")
        try:
            validate_public_tutor_text(value)
        except ValidationError as error:
            raise LessonDecisionError(
                "Do not include email addresses, phone numbers or links."
            ) from error

    with transaction.atomic():
        lesson = (
            Lesson.objects.select_for_update()
            .filter(pk=lesson_id, tutor__user=tutor_user)
            .first()
        )
        if lesson is None:
            raise LessonNotFound

        now = timezone.now()
        if (
            lesson.status == Lesson.Status.CONFIRMED
            and lesson.outcome_at is None
        ):
            lesson_end = lesson.start_at + timedelta(
                minutes=lesson.duration_minutes,
            )
            if now <= lesson_end:
                raise LessonDecisionError(
                    "A lesson outcome can only be recorded after the lesson ends."
                )
            lesson.outcome_at = now
        elif (
            lesson.status in {
                Lesson.Status.COMPLETED,
                Lesson.Status.NO_SHOW,
            }
            and lesson.outcome_at is not None
        ):
            if now > lesson.outcome_at + timedelta(days=7):
                raise LessonDecisionError(
                    "The outcome can only be corrected within seven days."
                )
        else:
            raise LessonDecisionError(
                "Only an ended confirmed lesson can receive an outcome."
            )

        if (
            lesson.status == Lesson.Status.COMPLETED
            and status != Lesson.Status.COMPLETED
        ):
            from payments.models import PaymentEntry
            from payments.services import payment_status

            if payment_status(lesson) == PaymentEntry.Status.PAID:
                raise LessonDecisionError(
                    "A paid lesson cannot be changed from completed."
                )

        lesson.status = status
        if status == Lesson.Status.COMPLETED:
            lesson.progress_notes = progress_notes
            lesson.homework = homework
            lesson.notes_updated_at = now
        else:
            lesson.progress_notes = ""
            lesson.homework = ""
            lesson.notes_updated_at = None
        lesson.outcome_changed_by = tutor_user
        lesson.outcome_changed_at = now
        lesson.save(
            update_fields=(
                "status",
                "outcome_at",
                "outcome_changed_by",
                "outcome_changed_at",
                "progress_notes",
                "homework",
                "notes_updated_at",
                "updated_at",
            ),
        )
        return lesson


def _participant_lesson_snapshot(lesson_id):
    lesson = (
        Lesson.objects.select_related("tutor", "student")
        .filter(pk=lesson_id)
        .first()
    )
    if lesson is None:
        raise LessonNotFound
    return lesson


def get_lesson_actor_side(lesson, actor):
    if not actor.is_authenticated or not actor.is_active:
        return None
    if (
        actor.pk == lesson.tutor.user_id
        and actor.role == User.Role.TUTOR
    ):
        return "tutor"

    student = lesson.student
    student_profile = student.student_profile
    if (
        actor.pk == student.pk
        and actor.role == User.Role.STUDENT
        and not student_profile.is_minor
        and can_interact(actor)
    ):
        return "student"
    if (
        actor.role == User.Role.PARENT
        and student_profile.is_minor
        and get_approved_children(actor).filter(pk=student.pk).exists()
    ):
        return "student"
    return None


def _load_locked_lesson(lesson_id):
    snapshot = _participant_lesson_snapshot(lesson_id)
    return _lock_lesson_participants(snapshot)


def _close_pending_reschedules(lesson, actor=None, when=None):
    when = when or timezone.now()
    pending = RescheduleRequest.objects.select_for_update().filter(
        lesson=lesson,
        status=RescheduleRequest.Status.PENDING,
    )
    pending.update(
        status=RescheduleRequest.Status.CANCELLED,
        responded_by=actor,
        responded_at=when,
        updated_at=when,
    )


def cancel_lesson(*, lesson_id, actor, reason):
    with transaction.atomic():
        tutor, student_profile, lesson = _load_locked_lesson(lesson_id)
        if get_lesson_actor_side(lesson, actor) is None:
            raise LessonNotFound

        if lesson.status == Lesson.Status.CANCELLED:
            if lesson.cancelled_by_id == actor.pk or lesson.is_system_cancellation:
                return lesson
            raise LessonDecisionError("This lesson has already been cancelled.")
        if lesson.status not in {
            Lesson.Status.REQUESTED,
            Lesson.Status.CONFIRMED,
        }:
            raise LessonDecisionError(
                "Only requested or confirmed lessons can be cancelled."
            )

        now = timezone.now()
        if lesson.start_at <= now:
            raise LessonDecisionError("A lesson cannot be cancelled after it starts.")
        reason = _validate_reason(reason, "A cancellation reason")
        lesson.status = Lesson.Status.CANCELLED
        lesson.cancelled_by = actor
        lesson.cancelled_at = now
        lesson.cancellation_reason = reason
        lesson.cancellation_is_late = (
            lesson.start_at - now < lesson_notice_period()
        )
        lesson.is_system_cancellation = False
        lesson.save(
            update_fields=(
                "status",
                "cancelled_by",
                "cancelled_at",
                "cancellation_reason",
                "cancellation_is_late",
                "is_system_cancellation",
                "updated_at",
            ),
        )
        _close_pending_reschedules(lesson, actor=actor, when=now)
        from notifications.models import Notification

        _notify_lesson_event(
            lesson,
            Notification.Type.LESSON_CANCELLED,
            f"lesson:{lesson.pk}:cancelled",
            exclude=(actor,),
        )
        return lesson


def _reschedule_snapshot(reschedule_id):
    proposal = (
        RescheduleRequest.objects.select_related(
            "lesson__tutor",
            "lesson__student",
        )
        .filter(pk=reschedule_id)
        .first()
    )
    if proposal is None:
        raise LessonNotFound
    return proposal


def _load_locked_reschedule(reschedule_id):
    snapshot = _reschedule_snapshot(reschedule_id)
    tutor, student_profile, lesson = _lock_lesson_participants(
        snapshot.lesson,
    )
    proposal = (
        RescheduleRequest.objects.select_for_update(of=("self",))
        .select_related("proposed_by")
        .get(pk=snapshot.pk)
    )
    return tutor, student_profile, lesson, proposal


def _reschedule_proposer_side(lesson, proposal):
    if (
        proposal.proposed_by_id == lesson.tutor.user_id
        and proposal.proposed_by.role == User.Role.TUTOR
    ):
        return "tutor"
    if proposal.proposed_by_id == lesson.student_id:
        return "student"
    if proposal.proposed_by.role == User.Role.PARENT:
        return "student"
    raise LessonNotFound


def create_reschedule_request(
    *,
    lesson_id,
    actor,
    new_start_at,
    reason,
):
    with transaction.atomic():
        tutor, student_profile, lesson = _load_locked_lesson(lesson_id)
        actor_side = get_lesson_actor_side(lesson, actor)
        if actor_side is None:
            raise LessonNotFound
        if lesson.status != Lesson.Status.CONFIRMED:
            raise LessonDecisionError(
                "Only confirmed lessons can be rescheduled."
            )

        reason = _validate_reason(reason, "A reschedule reason")
        try:
            new_start_local = _as_uk_datetime(new_start_at)
        except LessonRequestError as error:
            raise LessonDecisionError(str(error)) from error
        if new_start_local == lesson.start_at.astimezone(UK_TIME_ZONE):
            raise LessonDecisionError(
                "Choose a different time from the current lesson time."
            )

        pending = (
            RescheduleRequest.objects.select_for_update()
            .filter(
                lesson=lesson,
                status=RescheduleRequest.Status.PENDING,
            )
            .first()
        )
        if pending is not None:
            if (
                pending.proposed_by_id == actor.pk
                and pending.new_start_at == new_start_local
                and pending.reason == reason
            ):
                return pending
            raise LessonDecisionError(
                "There is already a pending reschedule request for this lesson."
            )

        now = timezone.now()
        if lesson.start_at - now < lesson_notice_period():
            raise LessonDecisionError(
                "A reschedule must be proposed at least "
                f"{lesson_notice_period().total_seconds() / 3600:g} hours "
                "before the lesson."
            )
        try:
            new_start_local = _validate_lesson_start(
                new_start_local,
                lesson.duration_minutes,
            )
        except LessonRequestError as error:
            raise LessonDecisionError(str(error)) from error

        student = student_profile.user
        _validate_lesson_can_be_confirmed(
            tutor,
            student,
            lesson.booked_by,
            lesson,
            start_at=new_start_local,
        )
        proposal = RescheduleRequest.objects.create(
            lesson=lesson,
            new_start_at=new_start_local,
            reason=reason,
            proposed_by=actor,
            status=RescheduleRequest.Status.PENDING,
        )
        from notifications.models import Notification

        _notify_lesson_event(
            lesson,
            Notification.Type.RESCHEDULE_REQUESTED,
            f"reschedule:{proposal.pk}:requested",
            exclude=(actor,),
        )
        return proposal


def decide_reschedule_request(*, reschedule_id, actor, decision):
    if decision not in {"accept", "decline"}:
        raise LessonDecisionError("Choose accept or decline.")

    with transaction.atomic():
        tutor, student_profile, lesson, proposal = _load_locked_reschedule(
            reschedule_id,
        )
        actor_side = get_lesson_actor_side(lesson, actor)
        if actor_side is None:
            raise LessonNotFound
        proposer_side = _reschedule_proposer_side(lesson, proposal)
        if actor_side == proposer_side:
            raise LessonNotFound

        target_status = (
            RescheduleRequest.Status.ACCEPTED
            if decision == "accept"
            else RescheduleRequest.Status.DECLINED
        )
        if (
            proposal.status == target_status
            and proposal.responded_by_id == actor.pk
        ):
            return proposal
        if proposal.status != RescheduleRequest.Status.PENDING:
            raise LessonDecisionError(
                "This reschedule request is no longer pending."
            )
        if lesson.status != Lesson.Status.CONFIRMED:
            raise LessonDecisionError(
                "Only confirmed lessons can be rescheduled."
            )

        now = timezone.now()
        if decision == "accept":
            if lesson.start_at - now < lesson_notice_period():
                raise LessonDecisionError(
                    "The notice period for this reschedule has passed."
                )
            if get_lesson_actor_side(lesson, proposal.proposed_by) is None:
                raise LessonDecisionError(
                    "The person who proposed this reschedule is no longer "
                    "allowed to act for the student."
                )
            _validate_lesson_can_be_confirmed(
                tutor,
                student_profile.user,
                lesson.booked_by,
                lesson,
                start_at=proposal.new_start_at,
            )
            lesson.start_at = proposal.new_start_at
            lesson.save(update_fields=("start_at", "updated_at"))

        proposal.status = target_status
        proposal.responded_by = actor
        proposal.responded_at = now
        proposal.save(
            update_fields=(
                "status",
                "responded_by",
                "responded_at",
                "updated_at",
            ),
        )
        from notifications.models import Notification

        _notify_lesson_event(
            lesson,
            Notification.Type.RESCHEDULE_DECIDED,
            f"reschedule:{proposal.pk}:decision:{target_status}",
            exclude=(actor,),
        )
        return proposal


def withdraw_reschedule_request(*, reschedule_id, actor):
    with transaction.atomic():
        _, _, lesson, proposal = _load_locked_reschedule(reschedule_id)
        if get_lesson_actor_side(lesson, actor) is None:
            raise LessonNotFound
        if proposal.proposed_by_id != actor.pk:
            raise LessonNotFound
        if proposal.status == RescheduleRequest.Status.WITHDRAWN:
            return proposal
        if proposal.status != RescheduleRequest.Status.PENDING:
            raise LessonDecisionError(
                "Only a pending reschedule request can be withdrawn."
            )
        now = timezone.now()
        proposal.status = RescheduleRequest.Status.WITHDRAWN
        proposal.responded_by = actor
        proposal.responded_at = now
        proposal.save(
            update_fields=(
                "status",
                "responded_by",
                "responded_at",
                "updated_at",
            ),
        )
        from notifications.models import Notification

        _notify_lesson_event(
            lesson,
            Notification.Type.RESCHEDULE_DECIDED,
            f"reschedule:{proposal.pk}:withdrawn",
            exclude=(actor,),
        )
        return proposal


def _system_cancel_lesson(lesson, now):
    lesson.status = Lesson.Status.CANCELLED
    lesson.cancelled_by = None
    lesson.cancelled_at = now
    lesson.cancellation_reason = SYSTEM_CANCELLATION_REASON
    lesson.cancellation_is_late = (
        lesson.start_at - now < lesson_notice_period()
    )
    lesson.is_system_cancellation = True
    lesson.save(
        update_fields=(
            "status",
            "cancelled_by",
            "cancelled_at",
            "cancellation_reason",
            "cancellation_is_late",
            "is_system_cancellation",
            "updated_at",
        ),
    )
    _close_pending_reschedules(lesson, when=now)
    from notifications.models import Notification

    _notify_lesson_event(
        lesson,
        Notification.Type.LESSON_CANCELLED,
        f"lesson:{lesson.pk}:cancelled",
    )


def cancel_future_lessons_for_user(user):
    now = timezone.now()
    with transaction.atomic():
        affected = (
            Lesson.objects.filter(
                status__in=(Lesson.Status.REQUESTED, Lesson.Status.CONFIRMED),
                start_at__gt=now,
            )
            .filter(
                Q(tutor__user=user)
                | Q(student=user)
                | Q(booked_by=user)
            )
            .select_for_update(of=("self",))
            .select_related(
                "tutor__user",
                "student",
                "booked_by",
                "subject",
            )
            .order_by("pk")
        )
        cancelled_count = 0
        for lesson in affected:
            _system_cancel_lesson(lesson, now)
            cancelled_count += 1
        return cancelled_count


def cancel_future_lessons_after_badge_loss(tutor, badge_code):
    if badge_code not in {"IDENTITY", "ENHANCED_DBS"}:
        return 0

    cancelled_count = 0
    now = timezone.now()
    with transaction.atomic():
        tutor = TutorProfile.objects.select_for_update(of=("self",)).get(
            pk=tutor.pk,
        )
        candidate_lessons = Lesson.objects.filter(
            tutor=tutor,
            status__in=(Lesson.Status.REQUESTED, Lesson.Status.CONFIRMED),
            start_at__gt=now,
        )
        student_ids = sorted(
            set(candidate_lessons.values_list("student_id", flat=True))
        )
        list(
            StudentProfile.objects.select_for_update(of=("self",))
            .filter(user_id__in=student_ids)
            .order_by("user_id")
        )
        lessons = list(
            candidate_lessons.select_for_update(of=("self",))
            .select_related(
                "student__student_profile",
                "booked_by",
                "subject",
            )
            .order_by("pk")
        )
        badges = list(
            valid_badges_queryset()
            .filter(
                tutor=tutor,
                badge_type__code__in=("IDENTITY", "ENHANCED_DBS"),
            )
            .values_list("badge_type__code", "expires_on")
        )
        for lesson in lessons:
            lesson_date = lesson.start_at.astimezone(UK_TIME_ZONE).date()
            if not is_minor_on_date(lesson.student, lesson_date):
                continue
            date_valid_codes = {
                code
                for code, expires_on in badges
                if expires_on is None or expires_on >= lesson_date
            }
            if {"IDENTITY", "ENHANCED_DBS"}.issubset(date_valid_codes):
                continue

            _system_cancel_lesson(lesson, now)
            cancelled_count += 1
    return cancelled_count
