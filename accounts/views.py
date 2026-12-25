from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_not_required, login_required
from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.tokens import default_token_generator
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.contrib import messages
from django.utils import timezone
from django.utils.encoding import force_str
from django.utils.http import urlsafe_base64_decode
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from .forms import (
    ParentChildRegistrationForm,
    ParentCodeRequestForm,
    ProfileForm,
    RegistrationForm,
    ResendVerificationForm,
)
from .models import ParentLink, ParentProfile, StudentProfile
from .permissions import (
    RoleRequiredMixin,
    has_active_verified_parent_link,
    role_required,
    verified_email_required,
)
from .services import (
    ActiveParentLinkExists,
    ParentCodeLookupRefused,
    cancel_parent_link,
    decide_parent_link,
    format_parent_link_code,
    get_approved_children,
    lookup_parent_by_code,
    request_parent_link,
    end_parent_link,
)
from .verification import (
    CHILD_SETUP_RESEND_COOLDOWN,
    EMAIL_VERIFICATION_MAX_AGE,
    EMAIL_VERIFICATION_RESEND_COOLDOWN,
    EMAIL_VERIFICATION_SALT,
    send_verification_email,
    send_child_setup_email,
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

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["student_profile"] = self.request.user.student_profile
        context["parent_links"] = (
            ParentLink.objects.filter(student=self.request.user)
            .select_related("parent")
            .order_by("-requested_at")
        )
        context["parent_code_form"] = ParentCodeRequestForm()
        context["unlinked_minor"] = (
            context["student_profile"].is_minor
            and not has_active_verified_parent_link(self.request.user)
        )
        context["parent_link_status"] = (
            "pending"
            if context["parent_links"].filter(
                status=ParentLink.Status.PENDING,
            ).exists()
            else "none"
        )
        return context


class ParentDashboardView(RoleRequiredMixin, TemplateView):
    allowed_roles = (User.Role.PARENT,)
    template_name = "accounts/parent_dashboard.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.request.user.is_active and self.request.user.is_email_verified:
            context["parent_link_code"] = format_parent_link_code(
                self.request.user.parent_profile.link_code
            )
            context["pending_parent_links"] = (
                ParentLink.objects.filter(
                    parent=self.request.user,
                    status=ParentLink.Status.PENDING,
                )
                .select_related("student")
                .order_by("requested_at")
            )
            context["approved_children"] = get_approved_children(
                self.request.user
            ).order_by("first_name", "last_name", "pk")
        return context


@role_required(User.Role.PARENT)
@verified_email_required
def parent_child_detail(request, profile_uuid):
    child = get_object_or_404(
        get_approved_children(request.user),
        student_profile__uuid=profile_uuid,
    )
    return render(
        request,
        "accounts/parent_child_detail.html",
        {"child": child},
    )


@role_required(User.Role.PARENT)
@verified_email_required
def register_child(request):
    if request.method == "POST":
        form = ParentChildRegistrationForm(request.POST)
        if form.is_valid():
            now = timezone.now()
            with transaction.atomic():
                child = User.objects.create_user(
                    email=form.cleaned_data["email"],
                    role=User.Role.STUDENT,
                    password=None,
                    first_name=form.cleaned_data["first_name"],
                    last_name=form.cleaned_data["last_name"],
                )
                profile = child.student_profile
                profile.date_of_birth = form.cleaned_data["date_of_birth"]
                profile.save(update_fields=("date_of_birth", "updated_at"))
                link = ParentLink.objects.create(
                    student=child,
                    parent=request.user,
                    status=ParentLink.Status.APPROVED,
                    decided_at=now,
                    consent_given_at=now,
                    consent_given_by=request.user,
                    setup_email_sent_at=now,
                )
                send_child_setup_email(request, child)
            return redirect("accounts:parent_dashboard")
    else:
        form = ParentChildRegistrationForm()

    return render(request, "accounts/register_child.html", {"form": form})


@login_not_required
def set_child_password(request, uidb64, token):
    try:
        user_id = force_str(urlsafe_base64_decode(uidb64))
    except (TypeError, ValueError, OverflowError, UnicodeDecodeError):
        user_id = None

    user = User.objects.filter(pk=user_id).first() if user_id else None
    if (
        user is None
        or user.role != User.Role.STUDENT
        or user.is_email_verified
        or user.has_usable_password()
        or not default_token_generator.check_token(user, token)
    ):
        return render(request, "accounts/child_setup_invalid.html", status=400)

    if request.method == "POST":
        with transaction.atomic():
            user = User.objects.select_for_update().filter(pk=user.pk).first()
            if (
                user is None
                or user.role != User.Role.STUDENT
                or user.is_email_verified
                or user.has_usable_password()
                or not default_token_generator.check_token(user, token)
            ):
                return render(
                    request,
                    "accounts/child_setup_invalid.html",
                    status=400,
                )

            form = SetPasswordForm(user, request.POST)
            if form.is_valid():
                user = form.save(commit=False)
                user.email_verified_at = timezone.now()
                user.save(update_fields=("password", "email_verified_at", "updated_at"))
                return render(request, "accounts/child_setup_success.html")
    else:
        form = SetPasswordForm(user)

    return render(
        request,
        "accounts/set_child_password.html",
        {"form": form},
    )


@require_POST
@role_required(User.Role.PARENT)
@verified_email_required
def resend_child_setup_email(request, child_id):
    now = timezone.now()
    with transaction.atomic():
        link = get_object_or_404(
            ParentLink.objects.select_for_update().select_related("student"),
            parent=request.user,
            student_id__in=get_approved_children(request.user)
            .filter(pk=child_id)
            .values("pk"),
            status=ParentLink.Status.APPROVED,
        )
        child = link.student
        sent_at = link.setup_email_sent_at
        if (
            not child.is_email_verified
            and not child.has_usable_password()
            and (
                sent_at is None
                or now - sent_at >= CHILD_SETUP_RESEND_COOLDOWN
            )
        ):
            send_child_setup_email(request, child)
            link.setup_email_sent_at = now
            link.save(update_fields=("setup_email_sent_at", "updated_at"))

    messages.success(
        request,
        "If the child still needs to set a password, a setup email has been sent.",
    )
    return redirect("accounts:parent_dashboard")


@require_POST
@role_required(User.Role.STUDENT)
@verified_email_required
def request_parent_link_view(request):
    form = ParentCodeRequestForm(request.POST)
    if not form.is_valid():
        messages.error(
            request,
            "We couldn't send a link request. Check the code or try again later.",
        )
        return redirect("accounts:student_dashboard")

    try:
        parent_profile = lookup_parent_by_code(
            form.cleaned_data["code"],
            request.user,
            request.META.get("REMOTE_ADDR", ""),
        )
        request_parent_link(request.user, parent_profile.user)
    except (ParentCodeLookupRefused, ActiveParentLinkExists):
        messages.error(
            request,
            "We couldn't send a link request. Check the code or try again later.",
        )
        return redirect("accounts:student_dashboard")

    messages.success(request, "Your request has been sent.")
    return redirect("accounts:student_dashboard")


@require_POST
@role_required(User.Role.PARENT)
@verified_email_required
def decide_parent_link_view(request, link_id, decision):
    if decision not in (ParentLink.Status.APPROVED, ParentLink.Status.REJECTED):
        raise PermissionDenied

    with transaction.atomic():
        link = get_object_or_404(
            ParentLink.objects.select_for_update(),
            pk=link_id,
            parent=request.user,
        )
        result = decide_parent_link(link, decision)
        if result is None:
            raise PermissionDenied
    return redirect("accounts:parent_dashboard")


@require_POST
@role_required(User.Role.STUDENT)
@verified_email_required
def cancel_parent_link_view(request, link_id):
    with transaction.atomic():
        link = get_object_or_404(
            ParentLink.objects.select_for_update(),
            pk=link_id,
            student=request.user,
        )
        if cancel_parent_link(link) is None:
            raise PermissionDenied
    return redirect("accounts:student_dashboard")


@require_POST
@role_required(User.Role.STUDENT)
@verified_email_required
def student_end_parent_link_view(request, link_id):
    with transaction.atomic():
        link = get_object_or_404(
            ParentLink.objects.select_for_update().select_related("student"),
            pk=link_id,
            student=request.user,
        )
        if link.status == ParentLink.Status.ENDED:
            return redirect("accounts:student_dashboard")
        if link.status != ParentLink.Status.APPROVED:
            raise PermissionDenied
        if request.user.student_profile.is_minor:
            raise PermissionDenied
        end_parent_link(link)
    return redirect("accounts:student_dashboard")


@require_POST
@role_required(User.Role.STUDENT)
@verified_email_required
def keep_parent_access_view(request, link_id):
    with transaction.atomic():
        link = get_object_or_404(
            ParentLink.objects.select_for_update(),
            pk=link_id,
            student=request.user,
            status=ParentLink.Status.APPROVED,
        )
        profile = StudentProfile.objects.select_for_update().get(
            user=request.user,
        )
        if profile.is_minor:
            raise PermissionDenied
        if link.adult_consent_at is None:
            link.adult_consent_at = timezone.now()
            link.save(update_fields=("adult_consent_at", "updated_at"))
    messages.success(request, "Parent access has been kept.")
    return redirect("accounts:student_dashboard")


@require_POST
@role_required(User.Role.PARENT)
@verified_email_required
def parent_end_parent_link_view(request, link_id):
    with transaction.atomic():
        link = get_object_or_404(
            ParentLink.objects.select_for_update().select_related("student"),
            pk=link_id,
            parent=request.user,
            student_id__in=get_approved_children(request.user).values("pk"),
        )
        if link.status == ParentLink.Status.ENDED:
            return redirect("accounts:parent_dashboard")
        if link.status != ParentLink.Status.APPROVED:
            raise PermissionDenied
        if link.student.student_profile.is_minor:
            raise PermissionDenied
        end_parent_link(link)
    return redirect("accounts:parent_dashboard")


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
