from datetime import date, datetime, time, timedelta, timezone as datetime_timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.permissions import can_interact
from accounts.services import get_approved_children
from tutors.models import (
    AVAILABILITY_PERIOD_TIME_RANGES,
    AvailabilityPeriod,
    AvailabilitySlot,
    SubjectOffered,
    TutorProfile,
)
from tutors.services import has_valid_badge

from .models import Lesson

User = get_user_model()
UK_TIME_ZONE = ZoneInfo("Europe/London")
MAX_REQUEST_DAYS_AHEAD = 90
MAX_PENDING_REQUESTS = 10
AVAILABLE_PERIOD_TIMES = {
    period: tuple(
        time.fromisoformat(clock)
        for clock in AVAILABILITY_PERIOD_TIME_RANGES[period].split("-")
    )
    for period in AvailabilityPeriod
}


class LessonRequestError(Exception):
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

            if duration_minutes not in (30, 60, 90, 120, 150, 180):
                raise LessonRequestError(
                    "Choose a duration from 30 to 180 minutes in 30-minute steps."
                )

            start_local = _as_uk_datetime(start_at)
            now = timezone.now()
            now_uk = now.astimezone(UK_TIME_ZONE)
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
            if is_minor_on_date(locked_student, lesson_date):
                for code in ("IDENTITY", "ENHANCED_DBS"):
                    if not has_valid_badge(tutor, code, as_of=lesson_date):
                        raise LessonRequestError(
                            "This tutor does not meet the safeguarding requirements "
                            "for a student under 18 on the lesson date."
                        )

            existing_slots = list(
                AvailabilitySlot.objects.filter(tutor=tutor).values_list(
                    "day",
                    "period",
                )
            )
            if existing_slots:
                available_slots = set(existing_slots)
                weekday = start_local.weekday()
                if any(
                    (weekday, period) not in available_slots
                    for period in _periods_overlapped(
                        start_local,
                        duration_minutes,
                    )
                ):
                    raise LessonRequestError(
                        "The tutor is not available for the full lesson period."
                    )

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
                    return Lesson.objects.create(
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
            except IntegrityError as error:
                raise LessonRequestError(
                    "A lesson request already exists for this time."
                ) from error
    except User.DoesNotExist as error:
        raise LessonRequestError("The selected student is unavailable.") from error
