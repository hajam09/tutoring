from django import forms

from .models import PaymentEntry


class PaymentConfirmationForm(forms.Form):
    confirm = forms.BooleanField(required=True)


class PaymentEntryActionForm(forms.Form):
    confirm = forms.BooleanField(required=True)
    method = forms.ChoiceField(
        choices=tuple(
            choice
            for choice in PaymentEntry.Method.choices
            if choice[0] != PaymentEntry.Method.STRIPE
        )
    )
    note = forms.CharField(
        required=False,
        max_length=500,
        strip=True,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["method"].widget.attrs["class"] = "form-select"
        self.fields["note"].widget.attrs["class"] = "form-control"


class PaymentReversalForm(forms.Form):
    confirm = forms.BooleanField(required=True)
    note = forms.CharField(
        required=False,
        max_length=500,
        strip=True,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["note"].widget.attrs["class"] = "form-control"
