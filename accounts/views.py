from django.contrib.auth import get_user_model
from django.core import signing
from django.db import transaction
from django.shortcuts import redirect, render
from django.utils import timezone

from .forms import RegistrationForm, ResendVerificationForm
from .verification import (
    EMAIL_VERIFICATION_MAX_AGE,
    EMAIL_VERIFICATION_RESEND_COOLDOWN,
    EMAIL_VERIFICATION_SALT,
    send_verification_email,
)

User = get_user_model()


def register(request):
    if request.method == "POST":
        form = RegistrationForm(request.POST)
        if form.is_valid():
            user = form.save()
            send_verification_email(request, user)
            return redirect("accounts:check_email")
    else:
        form = RegistrationForm()

    return render(request, "accounts/register.html", {"form": form})


def check_email(request):
    return render(request, "accounts/check_email.html")


def _invalid_verification(request):
    return render(
        request,
        "accounts/verification_invalid.html",
        status=400,
    )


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
