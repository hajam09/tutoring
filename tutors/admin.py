from django.contrib import admin

from .models import TeachingFeature


@admin.register(TeachingFeature)
class TeachingFeatureAdmin(admin.ModelAdmin):
    list_display = ("name", "active")
    list_filter = ("active",)
    search_fields = ("name",)
