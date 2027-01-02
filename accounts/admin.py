from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.urls import reverse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _

from .forms import UserChangeForm, UserCreationForm
from .models import (
    DataExportAudit,
    DeletionRequest,
    LegalAcceptance,
    ParentLink,
    ParentLinkLookupLimit,
    ParentProfile,
    StudentProfile,
    User,
)


@admin.register(User)
class UserAdmin(DjangoUserAdmin):
    fieldsets = (
        (None, {"fields": ("email", "password", "picture_preview")}),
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
    list_display = ("email", "first_name", "last_name", "role", "is_staff")
    list_filter = ("role", "is_staff", "is_superuser", "is_active", "groups")
    search_fields = ("email", "first_name", "last_name")
    ordering = ("email",)
    readonly_fields = ("email_verified_at", "is_active", "picture_preview")

    @admin.display(description=_("Profile picture"))
    def picture_preview(self, obj):
        if not obj or not obj.picture:
            return _("No profile picture")
        return format_html(
            '<img src="{}" alt="Profile picture" width="128" height="128">',
            reverse("accounts:profile_picture", args=(obj.pk,)),
        )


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
    readonly_fields = (
        "consent_given_at",
        "consent_given_by",
        "consent_withdrawn_at",
        "consent_withdrawn_by",
        "adult_consent_at",
        "adult_lapse_notified_at",
    )
    search_fields = (
        "student__email",
        "student__first_name",
        "student__last_name",
        "parent__email",
        "parent__first_name",
        "parent__last_name",
    )


@admin.register(ParentLinkLookupLimit)
class ParentLinkLookupLimitAdmin(admin.ModelAdmin):
    list_display = ("scope", "window_started_at", "failures")
    readonly_fields = ("scope", "key", "window_started_at", "failures")

    def has_module_permission(self, request):
        return request.user.is_active and request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(LegalAcceptance)
class LegalAcceptanceAdmin(admin.ModelAdmin):
    list_display = ("user", "accepted_by", "terms_version", "privacy_version", "accepted_at")
    list_filter = ("terms_version", "privacy_version", "accepted_at")
    readonly_fields = (
        "user",
        "accepted_by",
        "terms_version",
        "privacy_version",
        "accepted_at",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(DataExportAudit)
class DataExportAuditAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "requested_by",
        "safeguarding_data_flagged",
        "created_at",
    )
    list_filter = ("safeguarding_data_flagged", "created_at")
    readonly_fields = (
        "user",
        "requested_by",
        "safeguarding_data_flagged",
        "created_at",
    )

    def has_module_permission(self, request):
        return (
            request.user.is_active
            and request.user.is_staff
            and request.user.has_perm("accounts.review_dataexportaudit")
        )

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(DeletionRequest)
class DeletionRequestAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "user",
        "requested_by",
        "status",
        "created_at",
        "review_link",
    )
    list_filter = ("status", "created_at")
    readonly_fields = (
        "user",
        "requested_by",
        "status",
        "reviewed_by",
        "reviewed_at",
        "review_note",
        "created_at",
        "updated_at",
    )

    @admin.display(description="Review")
    def review_link(self, obj):
        if obj.status != DeletionRequest.Status.PENDING:
            return obj.get_status_display()
        return format_html(
            '<a href="{}">Review request</a>',
            reverse("accounts:review_deletion_request", args=(obj.pk,)),
        )

    def has_module_permission(self, request):
        return (
            request.user.is_active
            and request.user.is_staff
            and request.user.has_perm("accounts.approve_deletionrequest")
        )

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
