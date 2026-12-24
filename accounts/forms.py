from django.contrib.auth.forms import (
    AdminUserCreationForm as DjangoAdminUserCreationForm,
    UserChangeForm as DjangoUserChangeForm,
)

from .models import User


class UserCreationForm(DjangoAdminUserCreationForm):
    class Meta(DjangoAdminUserCreationForm.Meta):
        model = User
        fields = ("email", "first_name", "last_name", "role")


class UserChangeForm(DjangoUserChangeForm):
    class Meta(DjangoUserChangeForm.Meta):
        model = User
        fields = "__all__"
