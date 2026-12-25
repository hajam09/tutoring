from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_not_required, login_required
from django.core import signing
from django.db import transaction
from django.http import HttpResponseNotAllowed
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from .forms import ProfileForm, RegistrationForm, ResendVerificationForm
from .models import ParentProfile, StudentProfile
from .permissions import (
    RoleRequiredMixin,
    role_required,
    verified_email_required,
)
from .services import format_parent_link_code
from .verification import (
    EMAIL_VERIFICATION_MAX_AGE,
    EMAIL_VERIFICATION_RESEND_COOLDOWN,
    EMAIL_VERIFICATION_SALT,
    send_verification_email,
)

User = get_user_model()


@login_not_required
def register(request):
    if request.method == "POST":
        form = RegistrationForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                user = form.save()
                if user.role == User.Role.STUDENT:
                    profile = StudentProfile.objects.get(user=user)
                    profile.date_of_birth = form.cleaned_data["date_of_birth"]
                    profile.save(update_fields=["date_of_birth", "updated_at"])
            send_verification_email(request, user)
            return redirect("accounts:check_email")
    else:
        form = RegistrationForm()

    return render(request, "accounts/register.html", {"form": form})


@login_not_required
def check_email(request):
    return render(request, "accounts/check_email.html")


def _invalid_verification(request):
    return render(
        request,
        "accounts/verification_invalid.html",
        status=400,
    )


@login_not_required
def verify_email(request, token):
    try:
        payload = signing.loads(
            token,
            salt=EMAIL_VERIFICATION_SALT,
            max_age=EMAIL_VERIFICATION_MAX_AGE,
        )
    except signing.BadSignature:
        return _invalid_verification(request)

    if not isinstance(payload, dict) or "user_id" not in payload:
        return _invalid_verification(request)

    with transaction.atomic():
        user = User.objects.select_for_update().filter(pk=payload["user_id"]).first()
        if user is None or user.email_verified_at is not None:
            return _invalid_verification(request)

        user.email_verified_at = timezone.now()
        user.save(update_fields=["email_verified_at"])

    return render(request, "accounts/verification_success.html")


@login_not_required
def resend_verification(request):
    if request.method == "POST":
        form = ResendVerificationForm(request.POST)
        if form.is_valid():
            now = timezone.now()
            with transaction.atomic():
                user = (
                    User.objects.select_for_update()
                    .filter(email__iexact=form.cleaned_data["email"])
                    .first()
                )
                if user is not None and not user.is_email_verified:
                    sent_at = user.email_verification_sent_at
                    if (
                        sent_at is None
                        or now - sent_at >= EMAIL_VERIFICATION_RESEND_COOLDOWN
                    ):
                        send_verification_email(request, user, sent_at=now)
            return redirect("accounts:check_email")
    else:
        form = ResendVerificationForm()

    return render(request, "accounts/resend_verification.html", {"form": form})


@login_required
def profile(request):
    user = request.user
    old_picture = user.picture

    if request.method == "POST":
        form = ProfileForm(request.POST, request.FILES, instance=user)
        if form.is_valid():
            user = form.save()
            if old_picture and old_picture.name != user.picture.name:
                old_picture.delete(save=False)
            return redirect("accounts:profile")
    else:
        form = ProfileForm(instance=user)

    student_profile = (
        user.student_profile if user.role == User.Role.STUDENT else None
    )
    return render(
        request,
        "accounts/profile.html",
        {
            "form": form,
            "student_profile": student_profile,
        },
    )


@login_required
def dashboard_redirect(request):
    dashboard_names = {
        User.Role.TUTOR: "accounts:tutor_dashboard",
        User.Role.STUDENT: "accounts:student_dashboard",
        User.Role.PARENT: "accounts:parent_dashboard",
    }
    if request.user.role == User.Role.ADMIN:
        return redirect("admin:index")

    dashboard_name = dashboard_names.get(request.user.role)
    if dashboard_name is None:
        from django.core.exceptions import PermissionDenied

        raise PermissionDenied
    return redirect(dashboard_name)


class TutorDashboardView(RoleRequiredMixin, TemplateView):
    allowed_roles = (User.Role.TUTOR,)
    template_name = "accounts/tutor_dashboard.html"


class StudentDashboardView(RoleRequiredMixin, TemplateView):
    allowed_roles = (User.Role.STUDENT,)
    template_name = "accounts/student_dashboard.html"


class ParentDashboardView(RoleRequiredMixin, TemplateView):
    allowed_roles = (User.Role.PARENT,)
    template_name = "accounts/parent_dashboard.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.request.user.is_email_verified:
            context["parent_link_code"] = format_parent_link_code(
                self.request.user.parent_profile.link_code
            )
        return context


@role_required(User.Role.PARENT)
@verified_email_required
def confirm_parent_link_code_regeneration(request):
    return render(request, "accounts/confirm_parent_link_code_regeneration.html")


@require_POST
@role_required(User.Role.PARENT)
@verified_email_required
def regenerate_parent_link_code(request):
    if request.POST.get("confirm") != "yes":
        return HttpResponseNotAllowed(["POST"])

    with transaction.atomic():
        profile = ParentProfile.objects.select_for_update().get(user=request.user)
        profile.link_code = ""
        profile.save(update_fields=["link_code", "updated_at"])
    return redirect("accounts:parent_dashboard")
