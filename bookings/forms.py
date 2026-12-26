from datetime import timezone as datetime_timezone
from zoneinfo import ZoneInfo

from django import forms
from django.core.exceptions import ValidationError

from accounts.models import User
from accounts.services import get_approved_children
from tutors.models import (
    Subject,
    SubjectOffered,
    TeachingLevel,
    validate_public_tutor_text,
)

from .models import Lesson

UK_TIME_ZONE = ZoneInfo("Europe/London")


class UKLocalDateTimeField(forms.DateTimeField):
    def __init__(self, **kwargs):
        kwargs.setdefault("input_formats", ("%Y-%m-%dT%H:%M",))
        kwargs.setdefault(
            "widget",
            forms.DateTimeInput(attrs={"type": "datetime-local"}),
        )
        super().__init__(**kwargs)

    def clean(self, value):
        value = super().clean(value)
        if value is None:
            return value
        local_value = value.astimezone(UK_TIME_ZONE)
        local_naive = local_value.replace(tzinfo=None)
        round_trip = (
            local_naive.replace(tzinfo=UK_TIME_ZONE)
            .astimezone(datetime_timezone.utc)
            .astimezone(UK_TIME_ZONE)
            .replace(tzinfo=None)
        )
        if round_trip != local_naive:
            raise ValidationError("Choose a valid UK local time.")
        return local_value


class LessonRequestForm(forms.Form):
    subject = forms.ModelChoiceField(queryset=Subject.objects.none())
    level = forms.ChoiceField(choices=())
    start_at = UKLocalDateTimeField()
    duration_minutes = forms.TypedChoiceField(
        coerce=int,
        choices=(
            (30, "30 minutes"),
            (60, "1 hour"),
            (90, "1 hour 30 minutes"),
            (120, "2 hours"),
            (150, "2 hours 30 minutes"),
            (180, "3 hours"),
        ),
    )

    def __init__(self, *args, tutor, requesting_user, **kwargs):
        super().__init__(*args, **kwargs)
        self.tutor = tutor
        self.requesting_user = requesting_user
        offers = SubjectOffered.objects.filter(tutor=tutor).select_related("subject")
        self.fields["subject"].queryset = Subject.objects.filter(
            pk__in=offers.values("subject_id"),
        ).distinct()
        self.fields["level"].choices = (
            ("", "Choose a level"),
            *sorted(
                {
                    (offer.level, offer.get_level_display())
                    for offer in offers
                },
            ),
        )
        if requesting_user.role == User.Role.PARENT:
            children = [
                child.pk
                for child in get_approved_children(requesting_user)
                if child.student_profile.is_minor
            ]
            self.fields["student"] = forms.ModelChoiceField(
                queryset=User.objects.filter(pk__in=children).select_related(
                    "student_profile",
                ),
                label="Student",
            )
        for name, field in self.fields.items():
            field.widget.attrs["class"] = "form-select" if name in {
                "subject",
                "level",
                "duration_minutes",
                "student",
            } else "form-control"

    def clean(self):
        cleaned_data = super().clean()
        subject = cleaned_data.get("subject")
        level = cleaned_data.get("level")
        if subject and level and not SubjectOffered.objects.filter(
            tutor=self.tutor,
            subject=subject,
            level=level,
        ).exists():
            self.add_error(
                "level",
                "This tutor does not offer that subject at this level.",
            )
        return cleaned_data

    def get_student(self):
        if self.requesting_user.role == User.Role.STUDENT:
            return self.requesting_user
        return self.cleaned_data["student"]


class LessonDecisionForm(forms.Form):
    confirm = forms.BooleanField(
        required=True,
        label="I confirm this decision",
    )
    decline_reason = forms.CharField(
        required=False,
        max_length=500,
        strip=True,
        validators=[validate_public_tutor_text],
        widget=forms.Textarea(attrs={"rows": 3}),
        label="Reason for declining (optional)",
    )


class LessonOutcomeForm(forms.Form):
    confirm = forms.BooleanField(
        required=True,
        label="I confirm this outcome",
    )
    status = forms.ChoiceField(
        choices=(
            (Lesson.Status.COMPLETED, "Completed"),
            (Lesson.Status.NO_SHOW, "No show"),
        ),
        label="Outcome",
    )
    progress_notes = forms.CharField(
        required=False,
        max_length=2000,
        strip=True,
        validators=[validate_public_tutor_text],
        widget=forms.Textarea(attrs={"rows": 5}),
        label="Progress notes",
    )
    homework = forms.CharField(
        required=False,
        max_length=2000,
        strip=True,
        validators=[validate_public_tutor_text],
        widget=forms.Textarea(attrs={"rows": 5}),
        label="Homework",
        help_text="Describe homework in words. Do not include contact details or links.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            if name != "confirm":
                field.widget.attrs["class"] = (
                    "form-select" if name == "status" else "form-control"
                )


class ActionConfirmationForm(forms.Form):
    confirm = forms.BooleanField(
        required=True,
        label="I confirm this action",
    )


class LessonCancellationForm(ActionConfirmationForm):
    reason = forms.CharField(
        required=True,
        max_length=500,
        strip=True,
        validators=[validate_public_tutor_text],
        widget=forms.Textarea(attrs={"rows": 3}),
        label="Reason for cancellation",
    )


class RescheduleRequestForm(ActionConfirmationForm):
    new_start_at = UKLocalDateTimeField(label="Proposed UK date and time")
    reason = forms.CharField(
        required=True,
        max_length=500,
        strip=True,
        validators=[validate_public_tutor_text],
        widget=forms.Textarea(attrs={"rows": 3}),
        label="Reason for rescheduling",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("new_start_at", "reason"):
            self.fields[name].widget.attrs["class"] = "form-control"


class LessonScheduleFilterForm(forms.Form):
    status = forms.ChoiceField(
        required=False,
        choices=(("", "All statuses"), *Lesson.Status.choices),
        label="Status",
    )

    def __init__(self, *args, children=None, **kwargs):
        super().__init__(*args, **kwargs)
        if children is not None:
            self.fields["child"] = forms.ModelChoiceField(
                queryset=children,
                required=False,
                empty_label="All approved children",
                label="Child",
            )
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-select"
