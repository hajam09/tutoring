from django import forms
from django.contrib.auth.forms import (
    AdminUserCreationForm as DjangoAdminUserCreationForm,
    UserChangeForm as DjangoUserChangeForm,
)
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError

from .models import StudentProfile, User


class RegistrationForm(forms.ModelForm):
    first_name = forms.CharField(max_length=150)
    last_name = forms.CharField(max_length=150)
    role = forms.ChoiceField(
        choices=(
            (User.Role.TUTOR, "Tutor"),
            (User.Role.STUDENT, "Student"),
            (User.Role.PARENT, "Parent"),
        )
    )
    date_of_birth = forms.CharField(
        required=False,
        help_text="Required for student accounts only.",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    password = forms.CharField(widget=forms.PasswordInput)
    password_confirmation = forms.CharField(widget=forms.PasswordInput)

    class Meta:
        model = User
        fields = ("first_name", "last_name", "email", "role")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            css_class = "form-select" if name == "role" else "form-control"
            field.widget.attrs["class"] = css_class

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        if User.objects.filter(email__iexact=email).exists():
            raise ValidationError("An account with this email address already exists.")
        return email

    def clean_date_of_birth(self):
        if self.cleaned_data.get("role") != User.Role.STUDENT:
            return None

        date_of_birth = forms.DateField(required=True).clean(
            self.cleaned_data["date_of_birth"]
        )
        profile = StudentProfile(date_of_birth=date_of_birth)
        try:
            profile.clean()
        except ValidationError as error:
            raise ValidationError(error.message_dict["date_of_birth"]) from error

        if profile.age < 13:
            raise ValidationError(
                "Students under 13 must ask a parent or guardian to register them."
            )
        return date_of_birth

    def clean(self):
        cleaned_data = super().clean()
        password = cleaned_data.get("password")
        confirmation = cleaned_data.get("password_confirmation")

        if password and confirmation and password != confirmation:
            self.add_error("password_confirmation", "The passwords do not match.")

        if password:
            user = User(
                first_name=cleaned_data.get("first_name", ""),
                last_name=cleaned_data.get("last_name", ""),
                email=cleaned_data.get("email", ""),
                role=cleaned_data.get("role", User.Role.STUDENT),
            )
            try:
                validate_password(password, user)
            except ValidationError as error:
                self.add_error("password", error)

        return cleaned_data

    def save(self, commit=True):
        user = super().save(commit=False)
        user.set_password(self.cleaned_data["password"])
        if commit:
            user.save()
        return user


class ResendVerificationForm(forms.Form):
    email = forms.EmailField()

    def clean_email(self):
        return self.cleaned_data["email"].strip().lower()


class UserCreationForm(DjangoAdminUserCreationForm):
    class Meta(DjangoAdminUserCreationForm.Meta):
        model = User
        fields = ("email", "first_name", "last_name", "role")


class UserChangeForm(DjangoUserChangeForm):
    class Meta(DjangoUserChangeForm.Meta):
        model = User
        fields = "__all__"
