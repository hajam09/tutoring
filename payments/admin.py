from django.contrib import admin

from .models import (
    PaymentEntry,
    PaymentReceipt,
    StripeCheckout,
    StripeWebhookEvent,
)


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


@admin.register(StripeCheckout)
class StripeCheckoutAdmin(admin.ModelAdmin):
    list_display = ("lesson", "payer", "amount", "currency", "status", "created_at")
    list_filter = ("status", "currency", "created_at")
    search_fields = ("lesson__student__email", "lesson__tutor__user__email")
    exclude = ("session_id", "session_url", "payment_intent_id", "refund_id")
    readonly_fields = (
        "lesson",
        "payer",
        "amount",
        "currency",
        "status",
        "session_expires_at",
        "refund_required",
        "created_at",
        "updated_at",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(StripeWebhookEvent)
class StripeWebhookEventAdmin(admin.ModelAdmin):
    list_display = ("event_id", "event_type", "processed_at")
    list_filter = ("event_type", "processed_at")
    search_fields = ("event_id",)
    readonly_fields = ("event_id", "event_type", "processed_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PaymentReceipt)
class PaymentReceiptAdmin(admin.ModelAdmin):
    list_display = ("receipt_number", "entry", "issued_at")
    search_fields = ("receipt_number", "entry__lesson__student__email")
    readonly_fields = ("entry", "receipt_number", "issued_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
