from io import BytesIO
import warnings

from django import forms
from django.contrib.auth.forms import (
    AdminUserCreationForm as DjangoAdminUserCreationForm,
    UserChangeForm as DjangoUserChangeForm,
)
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from PIL import Image, ImageOps, UnidentifiedImageError

from .models import StudentProfile, User


MAX_PROFILE_PICTURE_SIZE = 2 * 1024 * 1024
MAX_PROFILE_PICTURE_PIXELS = 20_000_000
PROFILE_PICTURE_FORMATS = {
    "JPEG": ("JPEG", "jpg"),
    "PNG": ("PNG", "png"),
    "WEBP": ("WEBP", "webp"),
}


class ProfilePictureField(forms.ImageField):
    def clean(self, data, initial=None):
        if data and hasattr(data, "size") and data.size > MAX_PROFILE_PICTURE_SIZE:
            raise ValidationError("Picture must be no larger than 2 MB.")

        uploaded_file = super().clean(data, initial)
        if not uploaded_file or not hasattr(uploaded_file, "read"):
            return uploaded_file

        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                uploaded_file.seek(0)
                with Image.open(uploaded_file) as image:
                    image_format = image.format
                    if image_format not in PROFILE_PICTURE_FORMATS:
                        raise ValidationError(
                            "Upload a JPEG, PNG or WebP picture."
                        )
                    image.verify()

                uploaded_file.seek(0)
                with Image.open(uploaded_file) as image:
                    width, height = image.size
                    if width * height > MAX_PROFILE_PICTURE_PIXELS:
                        raise ValidationError(
                            "Picture dimensions are too large."
                        )

                    image = ImageOps.exif_transpose(image)
                    image.thumbnail((512, 512), Image.Resampling.LANCZOS)
                    output_format, extension = PROFILE_PICTURE_FORMATS[image_format]
                    if output_format == "JPEG":
                        image = image.convert("RGB")
                    else:
                        image = image.copy()
                    image.info.clear()

                    output = BytesIO()
                    image.save(output, format=output_format)
        except ValidationError:
            raise
        except (
            OSError,
            Image.DecompressionBombError,
            Image.DecompressionBombWarning,
            UnidentifiedImageError,
        ) as error:
            raise ValidationError(
                "Upload a valid JPEG, PNG or WebP picture."
            ) from error

        image_content = output.getvalue()
        if len(image_content) > MAX_PROFILE_PICTURE_SIZE:
            raise ValidationError("Processed picture must be no larger than 2 MB.")
        processed_file = ContentFile(image_content, name=f"profile.{extension}")
        return processed_file


class RegistrationForm(forms.ModelForm):
    accept_legal = forms.BooleanField(
        label="I accept the current Terms and Privacy notice.",
    )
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
        self.order_fields(
            (
                "first_name",
                "last_name",
                "email",
                "role",
                "date_of_birth",
                "password",
                "password_confirmation",
                "accept_legal",
            )
        )
        for name, field in self.fields.items():
            if name == "role":
                css_class = "form-select"
            elif isinstance(field.widget, forms.CheckboxInput):
                css_class = "form-check-input"
            else:
                css_class = "form-control"
            field.widget.attrs["class"] = css_class
        self.fields["role"].widget.attrs["aria-controls"] = (
            "id_date_of_birth_group"
        )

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


class ParentCodeRequestForm(forms.Form):
    code = forms.CharField(max_length=32, strip=True)


class ParentChildRegistrationForm(forms.Form):
    first_name = forms.CharField(max_length=150)
    last_name = forms.CharField(max_length=150)
    email = forms.EmailField()
    date_of_birth = forms.DateField(
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    consent = forms.BooleanField(
        label="I confirm I am the child's parent or guardian and consent to this account."
    )
    accept_child_legal = forms.BooleanField(
        label="I accept the current Terms and Privacy notice for this child."
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = "form-control"
        self.fields["consent"].widget.attrs["class"] = "form-check-input"
        self.fields["accept_child_legal"].widget.attrs["class"] = "form-check-input"

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        if User.objects.filter(email__iexact=email).exists():
            raise ValidationError("An account with this email address already exists.")
        return email

    def clean_date_of_birth(self):
        date_of_birth = self.cleaned_data["date_of_birth"]
        profile = StudentProfile(date_of_birth=date_of_birth)
        try:
            profile.clean()
        except ValidationError as error:
            raise ValidationError(error.message_dict["date_of_birth"]) from error
        if profile.age >= 13:
            raise ValidationError("This form is only for children under 13.")
        return date_of_birth


class ProfileForm(forms.ModelForm):
    picture = ProfilePictureField(required=False, widget=forms.FileInput)
    clear_picture = forms.BooleanField(required=False)

    class Meta:
        model = User
        fields = ("first_name", "last_name", "picture")

    def save(self, commit=True):
        user = super().save(commit=False)
        if self.cleaned_data.get("clear_picture"):
            user.picture = None
        if commit:
            user.save()
        return user


class UserCreationForm(DjangoAdminUserCreationForm):
    class Meta(DjangoAdminUserCreationForm.Meta):
        model = User
        fields = ("email", "first_name", "last_name", "role")


class UserChangeForm(DjangoUserChangeForm):
    class Meta(DjangoUserChangeForm.Meta):
        model = User
        fields = "__all__"


class LegalAcceptanceForm(forms.Form):
    accept_legal = forms.BooleanField(
        label="I accept the current Terms and Privacy notice."
    )


class ReauthenticatedExportForm(forms.Form):
    password = forms.CharField(
        label="Confirm your password",
        widget=forms.PasswordInput,
    )
    child_id = forms.IntegerField(required=False, widget=forms.HiddenInput)


class ConfirmRequestForm(forms.Form):
    confirm = forms.BooleanField(label="I confirm this request.")
    subject_id = forms.IntegerField(required=False, widget=forms.HiddenInput)


class DeletionReviewForm(forms.Form):
    decision = forms.ChoiceField(
        choices=(
            ("APPROVED", "Approve and anonymise"),
            ("REJECTED", "Reject"),
        )
    )
    review_note = forms.CharField(
        required=False,
        max_length=500,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    confirm = forms.BooleanField(label="I have reviewed this request.")
