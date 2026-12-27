import mimetypes
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_not_required, login_required
from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.tokens import default_token_generator
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.http import (
    FileResponse,
    Http404,
    HttpResponse,
    HttpResponseNotAllowed,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.contrib import messages
from django.utils import timezone
from django.utils.encoding import force_str
from django.utils.http import urlsafe_base64_decode
from django.views.decorators.http import require_POST
from django.views.generic import TemplateView

from .forms import (
    ConfirmRequestForm,
    DeletionReviewForm,
    LegalAcceptanceForm,
    ParentChildRegistrationForm,
    ParentCodeRequestForm,
    ProfileForm,
    ReauthenticatedExportForm,
    RegistrationForm,
    ResendVerificationForm,
)
from .models import (
    DeletionRequest,
    ParentLink,
    ParentProfile,
    StudentProfile,
)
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
from .data_protection import (
    create_data_export,
    create_deletion_request,
    current_legal_versions,
    has_current_legal_acceptance,
    record_legal_acceptance,
    review_deletion_request,
    needs_parent_legal_acceptance,
    withdraw_child_consent,
)
from tutors.models import TutorProfile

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
                record_legal_acceptance(user)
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
            email_sent = False
            with transaction.atomic():
                user = (
                    User.objects.select_for_update()
                    .filter(email__iexact=form.cleaned_data["email"])
                    .first()
                )
                if user is not None and not user.is_email_verified:
                    sent_at = user.email_verification_sent_at
                    if (
                        settings.DEBUG
                        or sent_at is None
                        or now - sent_at >= EMAIL_VERIFICATION_RESEND_COOLDOWN
                    ):
                        send_verification_email(request, user, sent_at=now)
                        email_sent = True
            if settings.DEBUG and not email_sent:
                messages.info(
                    request,
                    "No verification email was sent. In development, use an "
                    "email address belonging to an unverified account.",
                )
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


@login_not_required
def profile_picture(request, user_id):
    user = get_object_or_404(User, pk=user_id)
    is_public_tutor = (
        user.role == User.Role.TUTOR
        and TutorProfile.objects.publicly_visible().filter(user_id=user.pk).exists()
    )
    is_owner = (
        user.is_active
        and request.user.is_authenticated
        and request.user.pk == user.pk
    )
    is_parent = (
        user.is_active
        and request.user.is_authenticated
        and get_approved_children(request.user).filter(pk=user.pk).exists()
    )
    is_permitted_staff = request.user.is_authenticated and (
        request.user.is_superuser
        or (request.user.is_staff and request.user.has_perm("accounts.view_user"))
    )
    if not (is_public_tutor or is_owner or is_parent or is_permitted_staff):
        raise Http404
    if not user.picture:
        raise Http404

    try:
        picture_file = user.picture.storage.open(user.picture.name, "rb")
    except FileNotFoundError:
        legacy_path = (Path(settings.MEDIA_ROOT) / user.picture.name).resolve()
        media_root = Path(settings.MEDIA_ROOT).resolve()
        if media_root not in legacy_path.parents or not legacy_path.is_file():
            raise Http404
        picture_file = legacy_path.open("rb")

    content_type = (
        mimetypes.guess_type(user.picture.name)[0] or "application/octet-stream"
    )
    return FileResponse(picture_file, content_type=content_type)


@login_not_required
def terms_page(request):
    terms_version, _ = current_legal_versions()
    return render(
        request,
        "accounts/legal_notice.html",
        {
            "notice_type": "Terms",
            "version": terms_version,
            "placeholder_heading": "Terms placeholder",
            "placeholder_text": (
                "PLACEHOLDER: Replace this section with terms reviewed and "
                "approved for this service."
            ),
        },
    )


@login_not_required
def privacy_page(request):
    _, privacy_version = current_legal_versions()
    return render(
        request,
        "accounts/legal_notice.html",
        {
            "notice_type": "Privacy notice",
            "version": privacy_version,
            "placeholder_heading": "Privacy notice placeholder",
            "placeholder_text": (
                "PLACEHOLDER: Replace this section with a privacy notice "
                "reviewed and approved for this service."
            ),
        },
    )


@login_required
def accept_legal(request):
    if needs_parent_legal_acceptance(request.user):
        return redirect("accounts:child_legal_required")
    if request.method == "POST":
        form = LegalAcceptanceForm(request.POST)
        if form.is_valid():
            record_legal_acceptance(request.user)
            return redirect("accounts:dashboard")
    else:
        form = LegalAcceptanceForm()
    terms_version, privacy_version = current_legal_versions()
    return render(
        request,
        "accounts/legal_acceptance.html",
        {
            "form": form,
            "terms_version": terms_version,
            "privacy_version": privacy_version,
        },
    )


def _export_subject(request, child_id):
    if not child_id:
        return request.user
    if request.user.role != User.Role.PARENT:
        raise Http404
    child = get_object_or_404(
        get_approved_children(request.user),
        pk=child_id,
    )
    profile = child.student_profile
    if profile.date_of_birth is None or profile.age >= 13:
        raise Http404
    return child


@login_required
def child_legal_required(request):
    return render(request, "accounts/child_legal_required.html")


@role_required(User.Role.PARENT)
@verified_email_required
def accept_child_legal(request, child_id):
    child = get_object_or_404(
        get_approved_children(request.user),
        pk=child_id,
    )
    profile = child.student_profile
    if profile.date_of_birth is not None and profile.age >= 13:
        raise Http404
    if request.method == "POST":
        form = LegalAcceptanceForm(request.POST)
        if form.is_valid():
            record_legal_acceptance(child, accepted_by=request.user)
            messages.success(request, "The current notices were accepted for the child.")
            return redirect("accounts:parent_child_detail", profile_uuid=profile.uuid)
    else:
        form = LegalAcceptanceForm()
    terms_version, privacy_version = current_legal_versions()
    return render(
        request,
        "accounts/child_legal_acceptance.html",
        {
            "child": child,
            "form": form,
            "terms_version": terms_version,
            "privacy_version": privacy_version,
        },
    )


@login_required
def export_data(request):
    child_id = (
        request.POST.get("child_id")
        if request.method == "POST"
        else request.GET.get("child_id")
    )
    subject = _export_subject(request, child_id)
    if request.method == "POST":
        form = ReauthenticatedExportForm(request.POST)
        if form.is_valid():
            if not request.user.check_password(form.cleaned_data["password"]):
                form.add_error("password", "The password did not match.")
            else:
                archive_data = create_data_export(
                    subject,
                    requested_by=request.user,
                )
                response = HttpResponse(
                    archive_data,
                    content_type="application/zip",
                )
                response["Content-Disposition"] = (
                    'attachment; filename="tutoring-data-export.zip"'
                )
                response["Cache-Control"] = "private, no-store"
                return response
    else:
        form = ReauthenticatedExportForm(initial={"child_id": child_id})
    return render(
        request,
        "accounts/data_export.html",
        {"form": form, "exported_user": subject},
    )


def _deletion_subject(request, child_id):
    if not child_id:
        return request.user
    if request.user.role != User.Role.PARENT:
        raise Http404
    child = get_object_or_404(
        get_approved_children(request.user),
        pk=child_id,
    )
    profile = child.student_profile
    if profile.date_of_birth is None or profile.age >= 13:
        raise Http404
    return child


@login_required
def request_deletion(request):
    child_id = (
        request.POST.get("subject_id")
        if request.method == "POST"
        else request.GET.get("child_id")
    )
    subject = _deletion_subject(request, child_id)
    if request.method == "POST":
        form = ConfirmRequestForm(request.POST)
        if form.is_valid():
            if DeletionRequest.objects.filter(
                user=subject,
                status=DeletionRequest.Status.PENDING,
            ).exists():
                messages.info(request, "A deletion request is already pending.")
            else:
                try:
                    with transaction.atomic():
                        create_deletion_request(
                            subject,
                            requested_by=request.user,
                        )
                except IntegrityError:
                    messages.info(request, "A deletion request is already pending.")
                else:
                    messages.success(
                        request,
                        "Your deletion request has been sent for staff review.",
                    )
            return redirect("accounts:profile")
    else:
        form = ConfirmRequestForm(initial={"subject_id": child_id})
    return render(
        request,
        "accounts/deletion_request.html",
        {"form": form, "subject": subject, "subject_id": child_id},
    )


@role_required(User.Role.PARENT)
@verified_email_required
def withdraw_child_consent_view(request, child_id):
    link = get_object_or_404(
        ParentLink.objects.select_related("student__student_profile"),
        parent=request.user,
        student_id__in=get_approved_children(request.user).values("pk"),
        student_id=child_id,
        status=ParentLink.Status.APPROVED,
        consent_given_by=request.user,
    )
    profile = link.student.student_profile
    if profile.date_of_birth is None or profile.age >= 13:
        raise Http404
    if request.method == "POST":
        form = ConfirmRequestForm(request.POST)
        if form.is_valid():
            withdraw_child_consent(request.user, link.student)
            messages.success(
                request,
                "The child account has been deactivated and future lessons cancelled.",
            )
            return redirect("accounts:parent_dashboard")
    else:
        form = ConfirmRequestForm()
    return render(
        request,
        "accounts/withdraw_child_consent.html",
        {"form": form, "child": link.student},
    )


@login_required
def review_deletion_request_view(request, request_id):
    if not (
        request.user.is_active
        and request.user.is_staff
        and request.user.has_perm("accounts.approve_deletionrequest")
    ):
        raise PermissionDenied
    deletion_request = get_object_or_404(
        DeletionRequest.objects.select_related("user", "requested_by"),
        pk=request_id,
    )
    if request.method == "POST":
        form = DeletionReviewForm(request.POST)
        if form.is_valid():
            review_deletion_request(
                deletion_request.pk,
                request.user,
                form.cleaned_data["decision"],
                form.cleaned_data["review_note"],
            )
            messages.success(request, "The deletion request has been reviewed.")
            return redirect("admin:accounts_deletionrequest_changelist")
    else:
        form = DeletionReviewForm()
    return render(
        request,
        "accounts/deletion_review.html",
        {"form": form, "deletion_request": deletion_request},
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
    consent_link = ParentLink.objects.filter(
        parent=request.user,
        student=child,
        status=ParentLink.Status.APPROVED,
        consent_given_by=request.user,
    ).first()
    return render(
        request,
        "accounts/parent_child_detail.html",
        {
            "child": child,
            "can_withdraw_child_consent": (
                child.student_profile.date_of_birth is not None
                and child.student_profile.age < 13
                and consent_link is not None
            ),
            "child_legal_acceptance_needed": (
                (child.student_profile.date_of_birth is None
                 or child.student_profile.age < 13)
                and not has_current_legal_acceptance(child)
            ),
        },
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
                record_legal_acceptance(child, accepted_by=request.user)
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
