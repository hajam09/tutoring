from pathlib import PurePosixPath

from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.decorators import permission_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Prefetch, Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render

from accounts.models import User
from accounts.permissions import role_required

from .forms import (
    EducationDeleteForm,
    EducationForm,
    TutorProfileForm,
    TutorQualificationDeleteForm,
    TutorQualificationForm,
)
from .models import (
    Education,
    TeachingFeature,
    TutorProfile,
    TutorQualification,
)


def _education_entries(profile):
    return profile.education.order_by("-start_date", "-pk")


def _qualification_entries(profile):
    return profile.qualifications.select_related("subject").order_by(
        "subject__name",
        "level",
        "pk",
    )


@role_required(User.Role.TUTOR)
def edit_profile(request):
    profile = get_object_or_404(
        TutorProfile.objects.prefetch_related("teaching_features"),
        user=request.user,
    )
    old_picture = request.user.picture

    if request.method == "POST":
        form = TutorProfileForm(
            request.POST,
            request.FILES,
            instance=profile,
            user=request.user,
        )
        if form.is_valid():
            new_picture = form.cleaned_data["picture"]
            clear_picture = form.cleaned_data["clear_picture"]
            with transaction.atomic():
                profile = form.save()
                picture_changed = False
                if clear_picture:
                    request.user.picture = None
                    picture_changed = bool(old_picture)
                elif new_picture:
                    request.user.picture = new_picture
                    picture_changed = True
                if picture_changed:
                    request.user.save(update_fields=("picture", "updated_at"))
            if old_picture and picture_changed:
                old_picture.delete(save=False)
            messages.success(request, "Your tutor profile has been saved.")
            return redirect("tutors:edit_profile")
    else:
        form = TutorProfileForm(instance=profile, user=request.user)

    return render(
        request,
        "tutors/edit_profile.html",
        {
            "form": form,
            "profile": profile,
            "preview_features": profile.teaching_features.filter(active=True),
            "education_entries": _education_entries(profile),
            "qualification_entries": _qualification_entries(profile),
        },
    )


@role_required(User.Role.TUTOR)
def education_add(request):
    profile = get_object_or_404(TutorProfile, user=request.user)
    if request.method == "POST":
        form = EducationForm(request.POST)
        if form.is_valid():
            education = form.save(commit=False)
            education.tutor = profile
            education.save()
            messages.success(request, "Education entry added.")
            return redirect("tutors:edit_profile")
    else:
        form = EducationForm()
    return render(
        request,
        "tutors/education_form.html",
        {"form": form, "title": "Add education"},
    )


@role_required(User.Role.TUTOR)
def education_edit(request, education_id):
    profile = get_object_or_404(TutorProfile, user=request.user)
    education = get_object_or_404(Education, pk=education_id, tutor=profile)
    if request.method == "POST":
        form = EducationForm(request.POST, instance=education)
        if form.is_valid():
            form.save()
            messages.success(request, "Education entry updated.")
            return redirect("tutors:edit_profile")
    else:
        form = EducationForm(instance=education)
    return render(
        request,
        "tutors/education_form.html",
        {"form": form, "title": "Edit education"},
    )


@role_required(User.Role.TUTOR)
def education_delete(request, education_id):
    profile = get_object_or_404(TutorProfile, user=request.user)
    education = get_object_or_404(Education, pk=education_id, tutor=profile)
    if request.method == "POST":
        form = EducationDeleteForm(request.POST)
        if form.is_valid():
            education.delete()
            messages.success(request, "Education entry deleted.")
            return redirect("tutors:edit_profile")
    else:
        form = EducationDeleteForm()
    return render(
        request,
        "tutors/education_confirm_delete.html",
        {"form": form, "education": education},
    )


@role_required(User.Role.TUTOR)
def qualification_add(request):
    profile = get_object_or_404(TutorProfile, user=request.user)
    if request.method == "POST":
        form = TutorQualificationForm(request.POST, request.FILES)
        if form.is_valid():
            qualification = form.save(commit=False)
            qualification.tutor = profile
            qualification.save()
            messages.success(request, "Qualification added.")
            return redirect("tutors:edit_profile")
    else:
        form = TutorQualificationForm()
    return render(
        request,
        "tutors/qualification_form.html",
        {"form": form, "title": "Add qualification"},
    )


@role_required(User.Role.TUTOR)
def qualification_edit(request, qualification_id):
    profile = get_object_or_404(TutorProfile, user=request.user)
    qualification = get_object_or_404(
        TutorQualification,
        pk=qualification_id,
        tutor=profile,
    )
    if request.method == "POST":
        form = TutorQualificationForm(
            request.POST,
            request.FILES,
            instance=qualification,
        )
        if form.is_valid():
            form.save()
            messages.success(request, "Qualification updated.")
            return redirect("tutors:edit_profile")
    else:
        form = TutorQualificationForm(instance=qualification)
    return render(
        request,
        "tutors/qualification_form.html",
        {"form": form, "title": "Edit qualification"},
    )


@role_required(User.Role.TUTOR)
def qualification_delete(request, qualification_id):
    profile = get_object_or_404(TutorProfile, user=request.user)
    qualification = get_object_or_404(
        TutorQualification,
        pk=qualification_id,
        tutor=profile,
    )
    if request.method == "POST":
        form = TutorQualificationDeleteForm(request.POST)
        if form.is_valid():
            qualification.delete()
            messages.success(request, "Qualification deleted.")
            return redirect("tutors:edit_profile")
    else:
        form = TutorQualificationDeleteForm()
    return render(
        request,
        "tutors/qualification_confirm_delete.html",
        {"form": form, "qualification": qualification},
    )


@permission_required("tutors.view_tutorqualification", raise_exception=True)
def download_qualification_certificate(request, qualification_id):
    if not request.user.is_active or not request.user.is_staff:
        raise PermissionDenied
    qualification = get_object_or_404(
        TutorQualification,
        pk=qualification_id,
    )
    certificate = qualification.certificate
    if not certificate or not certificate.storage.exists(certificate.name):
        raise Http404
    extension = PurePosixPath(certificate.name).suffix
    return FileResponse(
        certificate.open("rb"),
        as_attachment=True,
        filename=f"qualification-{qualification.pk}{extension}",
    )


@login_not_required
def public_profile(request, public_id):
    profiles = TutorProfile.objects.select_related("user").prefetch_related(
        Prefetch(
            "teaching_features",
            queryset=TeachingFeature.objects.filter(active=True),
        ),
        Prefetch(
            "education",
            queryset=Education.objects.order_by("-start_date", "-pk"),
        ),
        Prefetch(
            "qualifications",
            queryset=TutorQualification.objects.select_related("subject").order_by(
                "subject__name",
                "level",
                "pk",
            ),
        ),
    )
    profile = get_object_or_404(
        profiles.filter(
            Q(user__email_verified_at__isnull=False)
            | Q(user__is_superuser=True)
        ),
        public_id=public_id,
        is_published=True,
        user__role=User.Role.TUTOR,
        user__is_active=True,
    )
    return render(request, "tutors/public_profile.html", {"profile": profile})
