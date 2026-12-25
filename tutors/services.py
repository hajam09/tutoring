from django.db.models import Exists, OuterRef, Q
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


IDENTITY_REQUIRED_BADGE_CODES = {"ENHANCED_DBS"}


def valid_badges_queryset(code=None, as_of=None):
    as_of = as_of or timezone.localdate()
    queryset = TutorBadge.objects.filter(
        badge_type__active=True,
        status=TutorBadge.Status.APPROVED,
    ).filter(
        Q(expires_on__isnull=True)
        | Q(expires_on__gte=as_of),
    )
    if code is not None:
        queryset = queryset.filter(badge_type__code=code)
    return queryset


def filter_tutors_by_valid_badge(queryset, code):
    matches = valid_badges_queryset(code).filter(tutor_id=OuterRef("pk"))
    queryset = queryset.filter(Exists(matches))
    if code in IDENTITY_REQUIRED_BADGE_CODES:
        identity = valid_badges_queryset("IDENTITY").filter(
            tutor_id=OuterRef("pk"),
        )
        queryset = queryset.filter(Exists(identity))
    return queryset


def annotate_valid_identity(queryset):
    identity = valid_badges_queryset("IDENTITY").filter(
        tutor_id=OuterRef("pk"),
    )
    return queryset.annotate(has_valid_identity=Exists(identity))


def displayable_valid_badges(badges, has_identity=None):
    badges = list(badges)
    if has_identity is None:
        has_identity = any(
            badge.badge_type.code == "IDENTITY"
            for badge in badges
        )
    if has_identity:
        return badges
    return [
        badge for badge in badges
        if badge.badge_type.code not in IDENTITY_REQUIRED_BADGE_CODES
    ]


def get_valid_badges(tutor, as_of=None):
    if isinstance(tutor, TutorProfile):
        queryset = valid_badges_queryset(as_of=as_of).filter(tutor=tutor)
    elif getattr(tutor, "pk", None) is not None:
        queryset = valid_badges_queryset(as_of=as_of).filter(
            tutor__user_id=tutor.pk,
        )
    else:
        return []
    badges = list(
        queryset
        .select_related("badge_type")
        .order_by("badge_type__name", "pk")
    )
    return displayable_valid_badges(badges)


def get_public_badges(tutor):
    return public_badge_items(get_valid_badges(tutor))


def public_badge_items(badges, has_identity=None):
    public_badges = []
    for badge in displayable_valid_badges(badges, has_identity):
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


def has_valid_badge(tutor, code, as_of=None):
    return any(
        badge.badge_type.code == code
        for badge in get_valid_badges(tutor, as_of=as_of)
    )
