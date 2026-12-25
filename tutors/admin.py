from django import forms
from django.contrib import admin
from django.urls import reverse
from django.utils.html import format_html

from .models import (
    BadgeType,
    Education,
    BadgeType,
    Subject,
    SubjectOffered,
    TeachingFeature,
    TutorQualification,
)


@admin.register(BadgeType)
class BadgeTypeAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "active")
    list_filter = ("active",)
    search_fields = ("code", "name")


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


@admin.register(Subject)
class SubjectAdmin(admin.ModelAdmin):
    list_display = ("name", "active")
    list_filter = ("active",)
    search_fields = ("name",)


class TutorQualificationAdminForm(forms.ModelForm):
    class Meta:
        model = TutorQualification
        fields = "__all__"
        widgets = {"certificate": forms.FileInput}


@admin.register(TutorQualification)
class TutorQualificationAdmin(admin.ModelAdmin):
    form = TutorQualificationAdminForm
    list_display = (
        "tutor",
        "subject",
        "level",
        "grade",
        "certificate_download",
    )
    list_filter = ("level", "subject")
    search_fields = ("tutor__user__email", "subject__name", "grade")
    readonly_fields = ("certificate_download",)

    @admin.display(description="Certificate")
    def certificate_download(self, obj):
        if not obj.certificate:
            return "No certificate"
        url = reverse(
            "tutors:qualification_certificate",
            kwargs={"qualification_id": obj.pk},
        )
        return format_html('<a href="{}">Download certificate</a>', url)


@admin.register(SubjectOffered)
class SubjectOfferedAdmin(admin.ModelAdmin):
    list_display = ("tutor", "subject", "level", "price_per_hour")
    list_filter = ("level", "subject")
    search_fields = ("tutor__user__email", "subject__name")
