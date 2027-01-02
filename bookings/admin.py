from django.contrib import admin

from .models import Lesson, RescheduleRequest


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


@admin.register(Lesson)
class LessonAdmin(admin.ModelAdmin):
    list_display = (
        "start_at",
        "tutor",
        "student",
        "subject",
        "status",
        "amount",
    )
    list_filter = ("status", "level", "start_at")
    search_fields = ("student__email", "tutor__user__email", "subject__name")


@admin.register(RescheduleRequest)
class RescheduleRequestAdmin(ReadOnlyAdmin):
    list_display = ("lesson", "new_start_at", "proposed_by", "status", "responded_at")
    list_filter = ("status", "new_start_at")
    search_fields = (
        "lesson__student__email",
        "lesson__tutor__user__email",
        "reason",
    )
