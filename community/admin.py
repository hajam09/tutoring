from django.contrib import admin
from django.db.models import Case, IntegerField, Value, When
from django.utils import timezone

from .models import (
    CommunityComment,
    ContactEnquiry,
    Conversation,
    Message,
    ModerationAuditEntry,
    Reaction,
    Report,
    Review,
    StaffConversationAccessAudit,
    SubmissionRateLimit,
    TutorQuestion,
)


@admin.register(ContactEnquiry)
class ContactEnquiryAdmin(admin.ModelAdmin):
    list_display = ("created_at", "name", "email", "subject", "handled")
    list_filter = ("handled", "created_at")
    search_fields = ("name", "email", "subject", "message")
    ordering = ("handled", "created_at", "pk")
    readonly_fields = (
        "name",
        "email",
        "subject",
        "message",
        "created_at",
        "handled_by",
        "handled_at",
    )
    fields = readonly_fields[:5] + ("handled",) + readonly_fields[5:]

    def has_module_permission(self, request):
        return (
            request.user.is_active
            and request.user.is_staff
            and request.user.has_perm("community.review_contactenquiry")
        )

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        if obj.handled and obj.handled_at is None:
            obj.handled_by = request.user
            obj.handled_at = timezone.now()
        elif not obj.handled:
            obj.handled_by = None
            obj.handled_at = None
        super().save_model(request, obj, form, change)


@admin.register(TutorQuestion)
class TutorQuestionAdmin(admin.ModelAdmin):
    list_display = (
        "created_at",
        "tutor",
        "asker",
        "subject",
        "answered_at",
        "hidden",
    )
    list_filter = ("hidden", "answered_at", "created_at")
    search_fields = ("question", "answer", "asker__email", "tutor__user__email")
    ordering = ("-created_at", "-pk")
    readonly_fields = (
        "tutor",
        "asker",
        "subject",
        "question",
        "answer",
        "answered_at",
        "created_at",
        "updated_at",
    )
    fields = readonly_fields + ("hidden",)

    def has_module_permission(self, request):
        return (
            request.user.is_active
            and request.user.is_staff
            and request.user.has_perm("community.moderate_accounts")
        )

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Review)
class ReviewAdmin(admin.ModelAdmin):
    list_display = ("created_at", "tutor", "reviewer", "rating", "hidden")
    list_filter = ("hidden", "rating", "created_at")
    search_fields = ("text", "reviewer__email", "tutor__user__email")
    ordering = ("-created_at", "-pk")
    readonly_fields = (
        "tutor",
        "reviewer",
        "rating",
        "text",
        "edited_at",
        "created_at",
        "updated_at",
    )
    fields = readonly_fields + ("hidden",)

    def has_module_permission(self, request):
        return (
            request.user.is_active
            and request.user.is_staff
            and request.user.has_perm("community.moderate_accounts")
        )

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(CommunityComment)
class CommunityCommentAdmin(admin.ModelAdmin):
    list_display = (
        "created_at",
        "question",
        "review",
        "author",
        "parent",
        "hidden",
        "deleted",
    )
    list_filter = ("hidden", "deleted", "created_at")
    search_fields = (
        "body",
        "author__email",
        "question__question",
        "review__text",
    )
    ordering = ("-created_at", "-pk")
    readonly_fields = (
        "question",
        "review",
        "author",
        "parent",
        "body",
        "deleted",
        "created_at",
        "updated_at",
    )
    fields = readonly_fields + ("hidden",)

    def has_module_permission(self, request):
        return (
            request.user.is_active
            and request.user.is_staff
            and request.user.has_perm("community.moderate_accounts")
        )

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Report)
class ReportAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "category",
        "status",
        "created_at",
        "reporter",
        "target_content_type",
        "target_object_id",
    )
    list_filter = ("category", "status", "created_at")
    ordering = ("created_at", "pk")
    search_fields = ("reporter__email", "details", "notes")
    readonly_fields = (
        "reporter",
        "target_content_type",
        "target_object_id",
        "category",
        "details",
        "created_at",
        "updated_at",
    )
    fields = readonly_fields + ("status", "handled_by", "notes")

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            safeguarding_priority=Case(
                When(category=Report.Category.SAFEGUARDING, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            ),
        ).order_by("safeguarding_priority", "created_at", "pk")

    def get_ordering(self, request):
        return ("safeguarding_priority", "created_at", "pk")

    def has_module_permission(self, request):
        return (
            request.user.is_active
            and request.user.is_staff
            and request.user.has_perm("community.review_reports")
        )

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        obj.handled_by = request.user
        super().save_model(request, obj, form, change)


@admin.register(ModerationAuditEntry)
class ModerationAuditEntryAdmin(admin.ModelAdmin):
    list_display = ("action", "target_content_type", "target_object_id", "actor", "created_at")
    list_filter = ("action", "created_at")
    readonly_fields = (
        "actor",
        "target_content_type",
        "target_object_id",
        "action",
        "reason",
        "was_active",
        "created_at",
    )

    def has_module_permission(self, request):
        return (
            request.user.is_active
            and request.user.is_staff
            and request.user.has_perm("community.moderate_accounts")
        )

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ReadOnlyAdmin(admin.ModelAdmin):
    def get_readonly_fields(self, request, obj=None):
        return tuple(
            field.name
            for field in (*self.model._meta.fields, *self.model._meta.many_to_many)
        )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class PrivateConversationAdmin(ReadOnlyAdmin):
    def has_module_permission(self, request):
        return False

    def has_view_permission(self, request, obj=None):
        return False


@admin.register(Conversation)
class ConversationAdmin(PrivateConversationAdmin):
    list_display = ("tutor", "student", "updated_at")
    search_fields = ("tutor__user__email", "student__email")


@admin.register(Message)
class MessageAdmin(PrivateConversationAdmin):
    list_display = ("conversation", "sender", "created_at", "removed")
    search_fields = (
        "conversation__student__email",
        "conversation__tutor__user__email",
    )


@admin.register(StaffConversationAccessAudit)
class StaffConversationAccessAuditAdmin(ReadOnlyAdmin):
    list_display = ("actor", "report", "conversation", "accessed_at")
    list_filter = ("accessed_at",)
    search_fields = ("actor__email", "report__details")

    def has_module_permission(self, request):
        return (
            request.user.is_active
            and request.user.is_staff
            and request.user.has_perm("community.review_reports")
        )

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)


@admin.register(SubmissionRateLimit)
class SubmissionRateLimitAdmin(admin.ModelAdmin):
    list_display = ("scope", "bucket_start", "count")
    list_filter = ("scope", "bucket_start")
    exclude = ("key_hash",)
    readonly_fields = ("scope", "bucket_start", "count")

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


@admin.register(Reaction)
class ReactionAdmin(ReadOnlyAdmin):
    list_display = ("user", "target_content_type", "target_object_id", "reaction")
    list_filter = ("reaction", "target_content_type")
    search_fields = ("user__email",)

    def has_module_permission(self, request):
        return (
            request.user.is_active
            and request.user.is_staff
            and request.user.has_perm("community.moderate_accounts")
        )

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)
