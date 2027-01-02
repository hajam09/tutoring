from django import forms
from django.contrib import admin
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html

from .forms import TutorBadgeReviewForm
from .models import (
    AvailabilitySlot,
    BadgeType,
    Education,
    Favourite,
    Subject,
    SubjectOffered,
    TeachingFeature,
    TutorBadge,
    TutorBadgeAudit,
    TutorProfile,
    TutorQualification,
)
from .services import has_valid_badge


@admin.register(BadgeType)
class BadgeTypeAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "active")
    list_filter = ("active",)
    search_fields = ("code", "name")


@admin.register(TutorBadge)
class TutorBadgeAdmin(admin.ModelAdmin):
    list_display = (
        "tutor",
        "badge_type",
        "status",
        "created_at",
        "reviewed_at",
        "review_actions",
    )
    list_filter = ("badge_type", "status")
    ordering = ("created_at", "pk")
    actions = None

    def has_module_permission(self, request):
        return (
            request.user.is_active
            and request.user.is_staff
            and request.user.has_perm("tutors.review_badges")
        )

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_urls(self):
        custom_urls = [
            path(
                "<path:object_id>/approve/",
                self.admin_site.admin_view(self.approve_view),
                name="tutors_tutorbadge_approve",
            ),
            path(
                "<path:object_id>/reject/",
                self.admin_site.admin_view(self.reject_view),
                name="tutors_tutorbadge_reject",
            ),
            path(
                "<path:object_id>/expire/",
                self.admin_site.admin_view(self.expire_view),
                name="tutors_tutorbadge_expire",
            ),
        ]
        return custom_urls + super().get_urls()

    @admin.display(description="Review")
    def review_actions(self, obj):
        if obj.status == TutorBadge.Status.PENDING:
            return format_html(
                '<a href="{}">Approve</a> &middot; <a href="{}">Reject</a>',
                reverse("admin:tutors_tutorbadge_approve", args=(obj.pk,)),
                reverse("admin:tutors_tutorbadge_reject", args=(obj.pk,)),
            )
        if obj.status == TutorBadge.Status.APPROVED:
            return format_html(
                '<a href="{}">Expire or revoke</a>',
                reverse("admin:tutors_tutorbadge_expire", args=(obj.pk,)),
            )
        return "No further review"

    def _review_permission_required(self, request):
        if not self.has_module_permission(request):
            raise PermissionDenied

    def _review(self, request, object_id, target_status):
        self._review_permission_required(request)
        application = get_object_or_404(
            TutorBadge.objects.select_related("tutor__user", "badge_type"),
            pk=object_id,
        )
        if application.tutor.user_id == request.user.pk:
            raise PermissionDenied

        expected_status = (
            TutorBadge.Status.APPROVED
            if target_status == TutorBadge.Status.EXPIRED
            else TutorBadge.Status.PENDING
        )
        form = TutorBadgeReviewForm(
            target_status=target_status,
            badge_type=application.badge_type,
        )
        if request.method == "POST":
            form = TutorBadgeReviewForm(
                request.POST,
                target_status=target_status,
                badge_type=application.badge_type,
            )
            with transaction.atomic():
                application = get_object_or_404(
                    TutorBadge.objects.select_for_update().select_related(
                        "tutor__user",
                        "badge_type",
                    ),
                    pk=object_id,
                )
                if application.tutor.user_id == request.user.pk:
                    raise PermissionDenied
                if application.status != expected_status:
                    return self._conflict_response(request, application)

                if form.is_valid():
                    if (
                        target_status == TutorBadge.Status.APPROVED
                        and application.badge_type.code == "ENHANCED_DBS"
                        and not has_valid_badge(application.tutor, "IDENTITY")
                    ):
                        form.add_error(
                            None,
                            "An approved, current Identity badge is required first.",
                        )
                    else:
                        self._save_review(request, application, target_status, form)
                        messages.success(request, "Badge application reviewed.")
                        return redirect("admin:tutors_tutorbadge_changelist")

        elif application.status != expected_status:
            return self._conflict_response(request, application)

        return self._render_review(request, application, target_status, form)

    def _save_review(self, request, application, target_status, form):
        previous_status = application.status
        reason = form.cleaned_data.get("reason", "")
        details = {}
        update_fields = [
            "status",
            "reviewed_by",
            "reviewed_at",
            "updated_at",
            "evidence",
        ]

        application.status = target_status
        application.reviewed_by = request.user
        application.reviewed_at = timezone.now()
        application.evidence = None
        if target_status == TutorBadge.Status.APPROVED:
            application.rejection_reason = ""
            application.expires_on = form.cleaned_data.get("expires_on")
            application.certificate_issued_on = form.cleaned_data.get(
                "certificate_issued_on",
            )
            application.certificate_original_seen = bool(
                form.cleaned_data.get("certificate_original_seen"),
            )
            application.certificate_name_matches_identity = bool(
                form.cleaned_data.get("certificate_name_matches_identity"),
            )
            application.children_barred_list_included = bool(
                form.cleaned_data.get("children_barred_list_included"),
            )
            details = {
                "expires_on": (
                    application.expires_on.isoformat()
                    if application.expires_on
                    else None
                ),
                "certificate_issued_on": (
                    application.certificate_issued_on.isoformat()
                    if application.certificate_issued_on
                    else None
                ),
                "certificate_original_seen": application.certificate_original_seen,
                "certificate_name_matches_identity": (
                    application.certificate_name_matches_identity
                ),
                "children_barred_list_included": (
                    application.children_barred_list_included
                ),
            }
            update_fields.extend(
                (
                    "rejection_reason",
                    "expires_on",
                    "certificate_issued_on",
                    "certificate_original_seen",
                    "certificate_name_matches_identity",
                    "children_barred_list_included",
                )
            )
        elif target_status == TutorBadge.Status.REJECTED:
            application.rejection_reason = reason
            update_fields.append("rejection_reason")

        application.save(update_fields=update_fields)
        TutorBadgeAudit.objects.create(
            tutor_badge=application,
            application_id=application.pk,
            tutor_profile_id=application.tutor_id,
            badge_code=application.badge_type.code,
            changed_by=request.user,
            previous_status=previous_status,
            new_status=target_status,
            reason=reason,
            details=details,
        )
        if (
            target_status
            in {TutorBadge.Status.REJECTED, TutorBadge.Status.EXPIRED}
            and application.badge_type.code in {"IDENTITY", "ENHANCED_DBS"}
        ):
            from bookings.services import cancel_future_lessons_after_badge_loss

            cancel_future_lessons_after_badge_loss(
                application.tutor,
                application.badge_type.code,
            )

    def _render_review(self, request, application, target_status, form):
        action_label = {
            TutorBadge.Status.APPROVED: "Approve",
            TutorBadge.Status.REJECTED: "Reject",
            TutorBadge.Status.EXPIRED: "Expire or revoke",
        }[target_status]
        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": f"{action_label} badge application",
            "application": application,
            "form": form,
            "action_label": action_label,
            "evidence_url": (
                reverse("tutors:badge_evidence", args=(application.pk,))
                if application.evidence
                else None
            ),
        }
        return render(
            request,
            "admin/tutors/tutorbadge/review.html",
            context,
        )

    def _conflict_response(self, request, application):
        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": "Application already reviewed",
            "application": application,
        }
        return render(
            request,
            "admin/tutors/tutorbadge/review_conflict.html",
            context,
            status=409,
        )

    def approve_view(self, request, object_id):
        return self._review(request, object_id, TutorBadge.Status.APPROVED)

    def reject_view(self, request, object_id):
        return self._review(request, object_id, TutorBadge.Status.REJECTED)

    def expire_view(self, request, object_id):
        return self._review(request, object_id, TutorBadge.Status.EXPIRED)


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


@admin.register(TutorProfile)
class TutorProfileAdmin(ReadOnlyAdmin):
    list_display = (
        "user",
        "is_published",
        "is_hidden",
        "teaches_online",
        "teaches_in_person",
        "town",
    )
    list_filter = (
        "is_published",
        "is_hidden",
        "teaches_online",
        "teaches_in_person",
    )
    search_fields = ("user__email", "user__first_name", "user__last_name", "town")

    def has_module_permission(self, request):
        return (
            request.user.is_active
            and request.user.is_staff
            and request.user.has_perm("community.moderate_accounts")
        )

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)


@admin.register(Favourite)
class FavouriteAdmin(ReadOnlyAdmin):
    list_display = ("user", "tutor", "created_at")
    list_filter = ("created_at",)
    search_fields = ("user__email", "tutor__user__email")


@admin.register(AvailabilitySlot)
class AvailabilitySlotAdmin(ReadOnlyAdmin):
    list_display = ("tutor", "day", "period")
    list_filter = ("day", "period")
    search_fields = ("tutor__user__email",)


@admin.register(TutorBadgeAudit)
class TutorBadgeAuditAdmin(ReadOnlyAdmin):
    list_display = (
        "badge_code",
        "tutor_profile_id",
        "previous_status",
        "new_status",
        "changed_by",
        "created_at",
    )
    list_filter = ("badge_code", "previous_status", "new_status", "created_at")
    search_fields = ("badge_code", "reason", "changed_by__email")

    def has_module_permission(self, request):
        return (
            request.user.is_active
            and request.user.is_staff
            and request.user.has_perm("tutors.review_badges")
        )

    def has_view_permission(self, request, obj=None):
        return self.has_module_permission(request)
