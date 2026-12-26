from django import forms

from .models import Report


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
