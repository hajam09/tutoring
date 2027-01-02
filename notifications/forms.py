from django import forms

from accounts.models import User


class EmailPreferenceForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ("email_notifications_enabled",)
        labels = {
            "email_notifications_enabled": "Email me about non-essential updates",
        }
        help_texts = {
            "email_notifications_enabled": (
                "Clear this option to stop non-essential notification emails."
            ),
        }
        widgets = {
            "email_notifications_enabled": forms.CheckboxInput(
                attrs={"class": "form-check-input"}
            ),
        }
