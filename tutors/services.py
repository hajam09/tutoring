from django.db.models import Q
from django.utils import timezone

from .models import TutorBadge, TutorProfile


PUBLIC_BADGE_COPY = {
    "IDENTITY": (
        "Identity verified",
        "Identity evidence was checked by the platform.",
    ),
    "ENHANCED_DBS": (
        "Enhanced DBS (children's barred list)",
        "This DBS certificate reflects information at its issue date and is not a guarantee of safety.",
    ),
    "SC_CLEARANCE": (
        "SC cleared",
        "SC clearance is national security vetting, not a child safeguarding or DBS check.",
    ),
    "QUALIFICATION": (
        "Qualification verified",
        "Evidence was checked; this does not mean every listed qualification was checked.",
    ),
    "TRUSTED_BY_SCHOOL": (
        "Trusted by school",
        "A school contact confirmed the tutor's relationship with the school.",
    ),
}


def get_valid_badges(tutor):
    if isinstance(tutor, TutorProfile):
        tutor_filter = {"tutor": tutor}
    elif getattr(tutor, "pk", None) is not None:
        tutor_filter = {"tutor__user_id": tutor.pk}
    else:
        return []
    badges = list(
        TutorBadge.objects.filter(
            badge_type__active=True,
            status=TutorBadge.Status.APPROVED,
            **tutor_filter,
        )
        .filter(
            Q(expires_on__isnull=True)
            | Q(expires_on__gte=timezone.localdate()),
        )
        .select_related("badge_type")
        .order_by("badge_type__name", "pk")
    )
    has_identity = any(
        badge.badge_type.code == "IDENTITY"
        for badge in badges
    )
    if not has_identity:
        badges = [
            badge for badge in badges
            if badge.badge_type.code != "ENHANCED_DBS"
        ]
    return badges


def get_public_badges(tutor):
    public_badges = []
    for badge in get_valid_badges(tutor):
        copy = PUBLIC_BADGE_COPY.get(badge.badge_type.code)
        if copy is None:
            continue
        public_badges.append(
            {
                "badge": badge,
                "label": copy[0],
                "explanation": copy[1],
            }
        )
    return public_badges


def has_valid_badge(tutor, code):
    return any(
        badge.badge_type.code == code
        for badge in get_valid_badges(tutor)
    )
