from django import forms
from django.db.models import Q
from django.utils import timezone

from accounts.forms import ProfilePictureField

from .models import (
    Education,
    Subject,
    TeachingFeature,
    TutorProfile,
    TutorQualification,
    SubjectOffered,
)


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
    picture = ProfilePictureField(required=False)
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
