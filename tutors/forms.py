from decimal import Decimal

from django import forms
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts.forms import ProfilePictureField

from .models import (
    AvailabilityPeriod,
    AvailabilitySlot,
    BadgeType,
    Education,
    Subject,
    TeachingFeature,
    TutorProfile,
    TutorQualification,
    TutorBadge,
    SubjectOffered,
    TeachingLevel,
)


def availability_slot_field_name(day, period):
    return f"slot_{day}_{period}"


class AvailabilityGridForm(forms.Form):
    def __init__(self, *args, slots=(), **kwargs):
        super().__init__(*args, **kwargs)
        selected_slots = {(slot.day, slot.period) for slot in slots}
        for day, day_label in AvailabilitySlot.Day.choices:
            for period in AvailabilityPeriod:
                field_name = availability_slot_field_name(day, period.value)
                self.fields[field_name] = forms.BooleanField(
                    required=False,
                    label=f"{day_label} {period.label}",
                )
                self.fields[field_name].widget.attrs.update(
                    {
                        "class": "form-check-input",
                        "aria-label": f"{day_label}, {period.label}",
                    }
                )
                if not self.is_bound:
                    self.initial[field_name] = (day, period.value) in selected_slots

    def clean(self):
        cleaned_data = super().clean()
        valid_slot_fields = set(self.fields)
        submitted_slot_fields = {
            key for key in self.data if key.startswith("slot_")
        }
        if submitted_slot_fields - valid_slot_fields:
            raise forms.ValidationError("Choose only valid days and periods.")
        if "day" in self.data or "period" in self.data:
            raise forms.ValidationError("Choose only valid days and periods.")

        getlist = getattr(self.data, "getlist", None)
        for field_name in submitted_slot_fields & valid_slot_fields:
            values = (
                getlist(field_name)
                if getlist is not None
                else [self.data[field_name]]
            )
            if len(values) > 1 or any(
                str(value).lower() not in {"on", "true", "1"}
                for value in values
            ):
                raise forms.ValidationError("Choose only valid days and periods.")
        return cleaned_data

    def save(self, tutor):
        if not self.is_valid():
            raise ValueError("The availability form must be valid before saving.")
        slots = [
            AvailabilitySlot(
                tutor=tutor,
                day=day,
                period=period.value,
            )
            for day, _ in AvailabilitySlot.Day.choices
            for period in AvailabilityPeriod
            if self.cleaned_data[
                availability_slot_field_name(day, period.value)
            ]
        ]
        with transaction.atomic():
            AvailabilitySlot.objects.filter(tutor=tutor).delete()
            AvailabilitySlot.objects.bulk_create(slots)
        return slots


class EducationForm(forms.ModelForm):
    class Meta:
        model = Education
        fields = ("school_name", "qualification", "start_date", "end_date")
        widgets = {
            "start_date": forms.DateInput(attrs={"type": "date"}),
            "end_date": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-control"


class EducationDeleteForm(forms.Form):
    confirm_delete = forms.BooleanField(
        required=True,
        label="I confirm I want to delete this education entry",
    )


class TutorQualificationForm(forms.ModelForm):
    clear_certificate = forms.BooleanField(
        required=False,
        label="Remove attached certificate",
    )

    class Meta:
        model = TutorQualification
        fields = ("subject", "level", "grade", "certificate")
        widgets = {"certificate": forms.FileInput}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        subjects = Subject.objects.filter(active=True)
        if self.instance.pk and self.instance.subject_id:
            subjects = Subject.objects.filter(
                Q(active=True) | Q(pk=self.instance.subject_id)
            )
        self.fields["subject"].queryset = subjects
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-control"
        self.fields["clear_certificate"].widget.attrs["class"] = "form-check-input"

    def save(self, commit=True):
        if (
            self.cleaned_data.get("clear_certificate")
            and not self.files.get(self.add_prefix("certificate"))
        ):
            self.instance.certificate = None
        return super().save(commit=commit)


class TutorQualificationDeleteForm(forms.Form):
    confirm_delete = forms.BooleanField(
        required=True,
        label="I confirm I want to delete this qualification",
    )


class TutorBadgeApplicationForm(forms.ModelForm):
    class Meta:
        model = TutorBadge
        fields = ("evidence", "tutor_note")
        widgets = {"evidence": forms.FileInput}

    def __init__(self, *args, tutor, badge_type, **kwargs):
        self.tutor = tutor
        self.badge_type = badge_type
        super().__init__(*args, **kwargs)
        note_only_badges = {"SC_CLEARANCE", "TRUSTED_BY_SCHOOL"}
        self.note_is_required = badge_type.code in note_only_badges
        self.fields["evidence"].required = not self.note_is_required
        self.fields["tutor_note"].required = self.note_is_required
        if self.note_is_required:
            self.fields["tutor_note"].label = "Who can confirm this badge?"
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-control"

    def clean(self):
        cleaned_data = super().clean()
        if TutorBadge.objects.filter(
            tutor=self.tutor,
            badge_type=self.badge_type,
            status=TutorBadge.Status.PENDING,
        ).exists():
            raise forms.ValidationError(
                "You already have a pending application for this badge."
            )
        return cleaned_data

    def save(self, commit=True):
        self.instance.tutor = self.tutor
        self.instance.badge_type = self.badge_type
        self.instance.status = TutorBadge.Status.PENDING
        return super().save(commit=commit)


class TutorBadgeWithdrawForm(forms.Form):
    confirm_withdraw = forms.BooleanField(
        required=True,
        label="I confirm I want to withdraw this application",
    )


class TutorBadgeReviewForm(forms.Form):
    confirm = forms.BooleanField(
        required=True,
        label="I confirm this review decision",
    )
    reason = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    expires_on = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
        label="Recheck date",
    )
    certificate_issued_on = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
        label="Certificate issue date",
    )
    certificate_original_seen = forms.BooleanField(
        required=False,
        label="Original certificate seen",
    )
    certificate_name_matches_identity = forms.BooleanField(
        required=False,
        label="Name matches verified identity",
    )
    children_barred_list_included = forms.BooleanField(
        required=False,
        label="Children's barred list included",
    )

    def __init__(self, *args, target_status, badge_type, **kwargs):
        self.target_status = target_status
        self.badge_type = badge_type
        super().__init__(*args, **kwargs)
        if target_status == TutorBadge.Status.REJECTED:
            self.fields["reason"].required = True
            self.fields["reason"].label = "Rejection reason"
        elif target_status == TutorBadge.Status.EXPIRED:
            self.fields["reason"].required = True
            self.fields["reason"].label = "Expiry or revocation reason"
        if (
            target_status == TutorBadge.Status.APPROVED
            and badge_type.code in {"ENHANCED_DBS", "SC_CLEARANCE"}
        ):
            self.fields["expires_on"].required = True
        if (
            target_status == TutorBadge.Status.APPROVED
            and badge_type.code == "ENHANCED_DBS"
        ):
            self.fields["certificate_issued_on"].required = True
            for name in (
                "certificate_original_seen",
                "certificate_name_matches_identity",
                "children_barred_list_included",
            ):
                self.fields[name].required = True

    def clean(self):
        cleaned_data = super().clean()
        expires_on = cleaned_data.get("expires_on")
        if expires_on and expires_on <= timezone.localdate():
            self.add_error("expires_on", "The recheck date must be in the future.")
        return cleaned_data


class TutorSearchForm(forms.Form):
    sort = forms.CharField(
        required=False,
        widget=forms.Select(
            choices=(
                ("newest", "Newest"),
                ("price_low", "Price: low to high"),
                ("price_high", "Price: high to low"),
                ("rating_high", "Highest rated"),
            )
        ),
    )
    subject = forms.ModelChoiceField(
        queryset=Subject.objects.filter(active=True),
        required=False,
        empty_label="Any subject",
    )
    level = forms.ChoiceField(
        required=False,
        choices=(("", "Any level"), *TeachingLevel.choices),
    )
    minimum_price = forms.DecimalField(
        required=False,
        min_value=Decimal("1.00"),
        max_value=Decimal("500.00"),
        max_digits=5,
        decimal_places=2,
        label="Minimum price per hour",
    )
    maximum_price = forms.DecimalField(
        required=False,
        min_value=Decimal("1.00"),
        max_value=Decimal("500.00"),
        max_digits=5,
        decimal_places=2,
        label="Maximum price per hour",
    )
    minimum_rating = forms.DecimalField(
        required=False,
        min_value=Decimal("1.0"),
        max_value=Decimal("5.0"),
        max_digits=2,
        decimal_places=1,
        label="Minimum rating",
        widget=forms.NumberInput(attrs={"step": "0.1"}),
    )
    day = forms.TypedChoiceField(
        required=False,
        coerce=int,
        empty_value=None,
        choices=(("", "Any day"), *AvailabilitySlot.Day.choices),
    )
    period = forms.ChoiceField(
        required=False,
        choices=(("", "Any period"), *AvailabilityPeriod.choices),
    )
    badges = forms.ModelMultipleChoiceField(
        queryset=BadgeType.objects.filter(active=True),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Badges",
    )
    mode = forms.ChoiceField(
        required=False,
        choices=(
            ("", "Any teaching mode"),
            ("online", "Online"),
            ("in_person", "In person"),
        ),
    )
    town = forms.CharField(
        required=False,
        max_length=128,
        label="Town (in-person tutors)",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            if name == "badges":
                field.widget.attrs["class"] = "form-check-input"
            else:
                field.widget.attrs["class"] = "form-select" if name in {
                    "subject",
                    "level",
                    "day",
                    "period",
                    "mode",
                } else "form-control"

    def clean_town(self):
        return self.cleaned_data["town"].strip()

    def clean_sort(self):
        sort = self.cleaned_data["sort"]
        if sort not in {
            "newest",
            "price_low",
            "price_high",
            "rating_high",
        }:
            return "newest"
        return sort

    def clean(self):
        cleaned_data = super().clean()
        minimum_price = cleaned_data.get("minimum_price")
        maximum_price = cleaned_data.get("maximum_price")
        if (
            minimum_price is not None
            and maximum_price is not None
            and minimum_price > maximum_price
        ):
            self.add_error(
                "maximum_price",
                "Maximum price must be at least the minimum price.",
            )
        return cleaned_data


class SubjectOfferedForm(forms.ModelForm):
    class Meta:
        model = SubjectOffered
        fields = ("subject", "level", "price_per_hour")

    def __init__(self, *args, tutor, **kwargs):
        self.tutor = tutor
        super().__init__(*args, **kwargs)
        subjects = Subject.objects.filter(active=True)
        if self.instance.pk and self.instance.subject_id:
            subjects = Subject.objects.filter(
                Q(active=True) | Q(pk=self.instance.subject_id)
            )
        self.fields["subject"].queryset = subjects
        self.fields["price_per_hour"].help_text = "Price in GBP per hour."
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-control"

    def clean_price_per_hour(self):
        price = self.cleaned_data["price_per_hour"]
        if price < 1 or price > 500:
            raise forms.ValidationError(
                "Enter a price between £1.00 and £500.00 per hour."
            )
        return price

    def clean(self):
        cleaned_data = super().clean()
        subject = cleaned_data.get("subject")
        level = cleaned_data.get("level")
        if subject and level:
            duplicate_offers = SubjectOffered.objects.filter(
                tutor=self.tutor,
                subject=subject,
                level=level,
            )
            if self.instance.pk:
                duplicate_offers = duplicate_offers.exclude(pk=self.instance.pk)
            if duplicate_offers.exists():
                self.add_error(
                    "level",
                    "You already offer this subject at this level.",
                )
        return cleaned_data


class SubjectOfferedDeleteForm(forms.Form):
    confirm_delete = forms.BooleanField(
        required=True,
        label="I confirm I want to delete this subject offer",
    )


class TutorProfileForm(forms.ModelForm):
    picture = ProfilePictureField(required=False, widget=forms.FileInput)
    clear_picture = forms.BooleanField(required=False)
    confirm_adult = forms.BooleanField(
        required=False,
        label="I am 18 or over",
    )

    class Meta:
        model = TutorProfile
        fields = (
            "summary",
            "about",
            "teaches_online",
            "teaches_in_person",
            "town",
            "teaching_features",
            "is_published",
        )
        widgets = {
            "about": forms.Textarea(attrs={"rows": 8}),
            "teaching_features": forms.CheckboxSelectMultiple(),
        }

    def __init__(self, *args, user, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        if self.instance.confirmed_adult_at is not None:
            self.initial["confirm_adult"] = True
        self.fields["teaching_features"].queryset = TeachingFeature.objects.filter(
            active=True,
        )
        for name, field in self.fields.items():
            if name in {"teaches_online", "teaches_in_person", "is_published"}:
                field.widget.attrs["class"] = "form-check-input"
            elif name == "teaching_features":
                field.widget.attrs["class"] = "form-check-input"
            else:
                field.widget.attrs["class"] = "form-control"
        self.fields["confirm_adult"].widget.attrs["class"] = "form-check-input"

    def clean(self):
        cleaned_data = super().clean()
        if not cleaned_data.get("is_published"):
            return cleaned_data

        if self.instance.is_hidden:
            self.add_error(
                "is_published",
                "This profile has been hidden by an administrator and cannot be republished.",
            )
        if not self.user.is_email_verified:
            self.add_error("is_published", "Verify your email before publishing.")
        if not self.instance.pk or not self.instance.subject_offers.exists():
            self.add_error(
                "is_published",
                "Add at least one subject and price before publishing.",
            )
        if not cleaned_data.get("summary", "").strip():
            self.add_error("summary", "A summary is required to publish.")
        if not cleaned_data.get("about", "").strip():
            self.add_error("about", "An about section is required to publish.")
        teaches_online = cleaned_data.get("teaches_online", False)
        teaches_in_person = cleaned_data.get("teaches_in_person", False)
        if not teaches_online and not teaches_in_person:
            self.add_error(
                "teaches_online",
                "Choose at least one teaching mode to publish.",
            )
        if teaches_in_person and not cleaned_data.get("town", "").strip():
            self.add_error("town", "A town is required for in-person teaching.")
        if not cleaned_data.get("confirm_adult"):
            self.add_error(
                "confirm_adult",
                "Confirm that you are 18 or over to publish.",
            )
        return cleaned_data

    def save(self, commit=True):
        profile = super().save(commit=False)
        if (
            profile.is_published
            and self.cleaned_data.get("confirm_adult")
            and profile.confirmed_adult_at is None
        ):
            profile.confirmed_adult_at = timezone.now()
        if commit:
            profile.save()
            self.save_m2m()
        return profile
