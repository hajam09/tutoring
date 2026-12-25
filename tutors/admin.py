from django.contrib import admin

from .models import Education, TeachingFeature


@admin.register(TeachingFeature)
class TeachingFeatureAdmin(admin.ModelAdmin):
    list_display = ("name", "active")
    list_filter = ("active",)
    search_fields = ("name",)


@admin.register(Education)
class EducationAdmin(admin.ModelAdmin):
    list_display = ("qualification", "school_name", "tutor", "start_date", "end_date")
    list_filter = ("start_date", "end_date")
    search_fields = ("school_name", "qualification", "tutor__user__email")
