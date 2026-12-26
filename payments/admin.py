from django.contrib import admin

from .models import PaymentEntry


@admin.register(PaymentEntry)
class PaymentEntryAdmin(admin.ModelAdmin):
    list_display = (
        "lesson",
        "type",
        "amount",
        "method",
        "recorded_by",
        "created_at",
    )
    list_filter = ("type", "method", "created_at")
    search_fields = ("lesson__student__email", "lesson__tutor__user__email")
    readonly_fields = (
        "lesson",
        "type",
        "amount",
        "method",
        "note",
        "recorded_by",
        "created_at",
        "reverses",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
