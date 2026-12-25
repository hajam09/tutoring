from django.db.models import Q
from django.utils import timezone

from .models import TutorBadge, TutorProfile


def has_valid_badge(tutor, code):
    profile = tutor
    if not isinstance(profile, TutorProfile):
        profile = getattr(tutor, "tutor_profile", None)
    if profile is None:
        return False
    return TutorBadge.objects.filter(
        tutor=profile,
        badge_type__code=code,
        status=TutorBadge.Status.APPROVED,
    ).filter(
        Q(expires_on__isnull=True) | Q(expires_on__gte=timezone.localdate()),
    ).exists()
