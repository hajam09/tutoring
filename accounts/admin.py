from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.utils.translation import gettext_lazy as _

from .forms import UserChangeForm, UserCreationForm
from .models import ParentLink, ParentProfile, StudentProfile, User


@admin.register(User)
class UserAdmin(DjangoUserAdmin):
    fieldsets = (
        (None, {"fields": ("email", "password", "picture")}),
        (_("Personal info"), {"fields": ("first_name", "last_name")}),
        (_("Role"), {"fields": ("role",)}),
        (_("Email verification"), {"fields": ("email_verified_at",)}),
        (
            _("Permissions"),
            {
                "fields": (
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                )
            },
        ),
        (_("Important dates"), {"fields": ("last_login", "date_joined")}),
    )
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": (
                    "email",
                    "first_name",
                    "last_name",
                    "role",
                    "usable_password",
                    "password1",
                    "password2",
                ),
            },
        ),
    )
    form = UserChangeForm
    add_form = UserCreationForm
    readonly_fields = ("email_verified_at", "is_active")
    list_display = ("email", "first_name", "last_name", "role", "is_staff")
    list_filter = ("role", "is_staff", "is_superuser", "is_active", "groups")
    search_fields = ("email", "first_name", "last_name")
    ordering = ("email",)


@admin.register(StudentProfile)
class StudentProfileAdmin(admin.ModelAdmin):
    fields = ("user", "date_of_birth")
    list_display = ("user", "date_of_birth")
    search_fields = ("user__email", "user__first_name", "user__last_name")


@admin.register(ParentProfile)
class ParentProfileAdmin(admin.ModelAdmin):
    fields = ("user", "link_code")
    readonly_fields = ("link_code",)
    list_display = ("user", "link_code")
    search_fields = ("user__email", "user__first_name", "user__last_name")


@admin.register(ParentLink)
class ParentLinkAdmin(admin.ModelAdmin):
    list_display = ("student", "parent", "status", "requested_at", "decided_at", "ended_at")
    list_filter = ("status",)
    readonly_fields = ("adult_consent_at", "adult_lapse_notified_at")
    search_fields = (
        "student__email",
        "student__first_name",
        "student__last_name",
        "parent__email",
        "parent__first_name",
        "parent__last_name",
    )
