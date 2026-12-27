from django import forms
from django.core.exceptions import ValidationError

from .models import ContactEnquiry, Report
from tutors.models import Subject, validate_public_tutor_text


class ContactEnquiryForm(forms.ModelForm):
    website = forms.CharField(
        required=False,
        widget=forms.HiddenInput(
            attrs={"tabindex": "-1", "autocomplete": "off"},
        ),
    )

    class Meta:
        model = ContactEnquiry
        fields = ("name", "email", "subject", "message")
        widgets = {
            "message": forms.Textarea(attrs={"rows": 6}),
        }

    def clean(self):
        cleaned_data = super().clean()
        for field_name in ("name", "email", "subject"):
            value = cleaned_data.get(field_name, "")
            if "\r" in value or "\n" in value:
                self.add_error(
                    field_name,
                    "Line breaks are not allowed in this field.",
                )
        return cleaned_data

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ("name", "email", "subject"):
            self.fields[name].strip = True
        for field in self.visible_fields():
            if field.name != "website":
                field.field.widget.attrs["class"] = "form-control"
        self.fields["website"].widget.attrs["class"] = "d-none"


class TutorQuestionForm(forms.Form):
    subject = forms.ModelChoiceField(queryset=Subject.objects.none())
    question = forms.CharField(
        max_length=3000,
        strip=True,
        widget=forms.Textarea(attrs={"rows": 4}),
        help_text="Do not include personal information, email addresses, phone numbers or links.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["subject"].queryset = Subject.objects.filter(active=True)
        self.fields["subject"].widget.attrs["class"] = "form-select"
        self.fields["question"].widget.attrs["class"] = "form-control"

    def clean_question(self):
        question = self.cleaned_data["question"]
        try:
            validate_public_tutor_text(question)
        except ValidationError as error:
            raise forms.ValidationError(error.messages) from error
        return question


class TutorAnswerForm(forms.Form):
    answer = forms.CharField(
        max_length=3000,
        strip=True,
        required=False,
        widget=forms.Textarea(attrs={"rows": 4}),
        help_text="Do not include email addresses, phone numbers or links.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["answer"].widget.attrs["class"] = "form-control"

    def clean_answer(self):
        answer = self.cleaned_data["answer"]
        try:
            validate_public_tutor_text(answer)
        except ValidationError as error:
            raise forms.ValidationError(error.messages) from error
        return answer


class ReviewForm(forms.Form):
    rating = forms.TypedChoiceField(
        choices=tuple(
            (rating, f"{rating} star{'s' if rating != 1 else ''}")
            for rating in range(1, 6)
        ),
        coerce=int,
    )
    text = forms.CharField(
        max_length=2000,
        strip=True,
        widget=forms.Textarea(attrs={"rows": 4}),
        help_text="Do not include personal information, email addresses, phone numbers or links.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["rating"].widget.attrs["class"] = "form-select"
        self.fields["text"].widget.attrs["class"] = "form-control"

    def clean_text(self):
        text = self.cleaned_data["text"]
        try:
            validate_public_tutor_text(text)
        except ValidationError as error:
            raise forms.ValidationError(error.messages) from error
        return text


class CommentForm(forms.Form):
    body = forms.CharField(
        max_length=2000,
        strip=True,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Do not include personal information, email addresses, phone numbers or links.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["body"].widget.attrs["class"] = "form-control"

    def clean_body(self):
        body = self.cleaned_data["body"]
        try:
            validate_public_tutor_text(body)
        except ValidationError as error:
            raise forms.ValidationError(error.messages) from error
        return body


class MessageForm(forms.Form):
    body = forms.CharField(
        max_length=2000,
        strip=True,
        widget=forms.Textarea(attrs={"rows": 4}),
        help_text="Messages are visible to the student's parent while the student is under 18. Do not include email addresses, phone numbers or links.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["body"].widget.attrs["class"] = "form-control"

    def clean_body(self):
        body = self.cleaned_data["body"]
        try:
            validate_public_tutor_text(body)
        except ValidationError as error:
            raise forms.ValidationError(error.messages) from error
        return body


class ReportForm(forms.Form):
    category = forms.ChoiceField(choices=Report.Category.choices)
    details = forms.CharField(
        max_length=3000,
        strip=True,
        widget=forms.Textarea(attrs={"rows": 6}),
        help_text="Describe what happened and when. Do not include unnecessary private information.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].widget.attrs["class"] = "form-select"
        self.fields["details"].widget.attrs["class"] = "form-control"


class ModerationActionForm(forms.Form):
    confirm = forms.BooleanField(required=True)
    reason = forms.CharField(
        max_length=1000,
        strip=True,
        widget=forms.Textarea(attrs={"rows": 4}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["reason"].widget.attrs["class"] = "form-control"
