from datetime import timedelta

from django.conf import settings
from django.core import signing
from django.core.mail import send_mail
from django.urls import reverse
from django.utils import timezone

EMAIL_VERIFICATION_SALT = "accounts.email-verification"
EMAIL_VERIFICATION_MAX_AGE = 3 * 24 * 60 * 60
EMAIL_VERIFICATION_RESEND_COOLDOWN = timedelta(minutes=5)


def create_verification_token(user):
    return signing.dumps({"user_id": user.pk}, salt=EMAIL_VERIFICATION_SALT)


def send_verification_email(request, user, sent_at=None):
    token = create_verification_token(user)
    verification_url = request.build_absolute_uri(
        reverse("accounts:verify_email", kwargs={"token": token})
    )
    sent_count = send_mail(
        subject="Verify your tutoring account",
        message=(
            "Verify your email address using the link below. "
            "The link expires in three days and can only be used once.\n\n"
            f"{verification_url}"
        ),
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[user.email],
        fail_silently=False,
    )
    if sent_count != 1:
        raise RuntimeError("The email verification message could not be sent.")

    user.email_verification_sent_at = sent_at or timezone.now()
    user.save(update_fields=["email_verification_sent_at"])
