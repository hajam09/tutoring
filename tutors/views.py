from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.db import transaction
from django.db.models import Prefetch, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from accounts.models import User
from accounts.permissions import role_required

from .forms import TutorProfileForm
from .models import TeachingFeature, TutorProfile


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
        },
    )


@login_not_required
def public_profile(request, public_id):
    profiles = TutorProfile.objects.select_related("user").prefetch_related(
        Prefetch(
            "teaching_features",
            queryset=TeachingFeature.objects.filter(active=True),
        )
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
