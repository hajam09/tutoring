from pathlib import PurePosixPath

from django.core.paginator import Paginator
from django.contrib import messages
from django.contrib.auth.decorators import login_required, login_not_required
from django.contrib.auth.decorators import permission_required
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import (
    Count,
    Exists,
    F,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Value,
)
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from accounts.models import User
from accounts.permissions import can_interact, role_required
from community.forms import CommentForm, ReviewForm
from community.models import CommunityComment, Reaction, Review
from community.services import annotate_public_review_stats, may_review_tutor

from .forms import (
    AvailabilityGridForm,
    EducationDeleteForm,
    EducationForm,
    TutorProfileForm,
    TutorQualificationDeleteForm,
    TutorQualificationForm,
    TutorBadgeApplicationForm,
    TutorBadgeWithdrawForm,
    TutorSearchForm,
    SubjectOfferedDeleteForm,
    SubjectOfferedForm,
    availability_slot_field_name,
)
from .models import (
    AVAILABILITY_PERIOD_HELP_TEXT,
    AvailabilityPeriod,
    AvailabilitySlot,
    BadgeType,
    Education,
    SubjectOffered,
    TeachingFeature,
    TutorProfile,
    TutorQualification,
    TutorBadge,
    TutorBadgeAudit,
    Favourite,
)
from .services import (
    annotate_valid_identity,
    filter_tutors_by_valid_badge,
    get_public_badges,
    public_badge_items,
    valid_badges_queryset,
)


def _education_entries(profile):
    return profile.education.order_by("-start_date", "-pk")


def _qualification_entries(profile):
    return profile.qualifications.select_related("subject").order_by(
        "subject__name",
        "level",
        "pk",
    )


def _subject_offers(profile):
    return profile.subject_offers.select_related("subject").order_by(
        "subject__name",
        "level",
        "pk",
    )


def _subject_offer_display(offers):
    offers = list(offers)
    return {
        "subject_offers": offers,
        "lowest_price": min(
            (offer.price_per_hour for offer in offers),
            default=None,
        ),
    }


def _availability_grid(slots, form=None):
    selected_slots = {(slot.day, slot.period) for slot in slots}
    rows = []
    for day, day_label in AvailabilitySlot.Day.choices:
        cells = []
        for period in AvailabilityPeriod:
            field_name = availability_slot_field_name(day, period.value)
            field = form[field_name] if form is not None else None
            cells.append(
                {
                    "period_label": period.label,
                    "is_available": (
                        bool(field.value())
                        if field is not None
                        else (day, period.value) in selected_slots
                    ),
                    "field": field,
                }
            )
        rows.append({"day_label": day_label, "cells": cells})
    return rows


@login_not_required
def search_tutors(request):
    form = TutorSearchForm(request.GET)
    page_obj = None
    querystring_params = request.GET.copy()
    querystring_params.pop("page", None)
    querystring = querystring_params.urlencode()

    if form.is_valid():
        filters = form.cleaned_data
        matching_offers = SubjectOffered.objects.filter(
            tutor_id=OuterRef("pk"),
        )
        if filters["subject"]:
            matching_offers = matching_offers.filter(
                subject=filters["subject"],
            )
        if filters["level"]:
            matching_offers = matching_offers.filter(level=filters["level"])
        if filters["minimum_price"] is not None:
            matching_offers = matching_offers.filter(
                price_per_hour__gte=filters["minimum_price"],
            )
        if filters["maximum_price"] is not None:
            matching_offers = matching_offers.filter(
                price_per_hour__lte=filters["maximum_price"],
            )

        profiles = TutorProfile.objects.publicly_visible().select_related("user")
        profiles = profiles.annotate(
            matching_price=Subquery(
                matching_offers.order_by("price_per_hour", "pk").values(
                    "price_per_hour",
                )[:1],
            ),
        ).filter(Exists(matching_offers))
        profiles = annotate_public_review_stats(profiles)

        if filters["day"] is not None or filters["period"]:
            matching_slots = AvailabilitySlot.objects.filter(
                tutor_id=OuterRef("pk"),
            )
            if filters["day"] is not None:
                matching_slots = matching_slots.filter(day=filters["day"])
            if filters["period"]:
                matching_slots = matching_slots.filter(
                    period=filters["period"],
                )
            profiles = profiles.filter(Exists(matching_slots))

        if filters["mode"] == "online":
            profiles = profiles.filter(teaches_online=True)
        elif filters["mode"] == "in_person":
            profiles = profiles.filter(teaches_in_person=True)
        if filters["town"]:
            profiles = profiles.filter(
                teaches_in_person=True,
                town__icontains=filters["town"],
            )
        if filters["minimum_rating"] is not None:
            profiles = profiles.filter(
                average_rating__gte=filters["minimum_rating"],
            )

        for badge_type in filters["badges"]:
            profiles = filter_tutors_by_valid_badge(
                profiles,
                badge_type.code,
            )

        profiles = annotate_valid_identity(profiles).prefetch_related(
            Prefetch(
                "badges",
                queryset=valid_badges_queryset().select_related("badge_type"),
                to_attr="valid_badges",
            ),
        )
        if request.user.is_authenticated:
            favourite_rows = Favourite.objects.filter(
                user=request.user,
                tutor_id=OuterRef("pk"),
            )
            profiles = profiles.annotate(is_favourite=Exists(favourite_rows))
        sort = filters["sort"]
        if sort == "price_low":
            profiles = profiles.order_by("matching_price", "-created_at", "-pk")
        elif sort == "price_high":
            profiles = profiles.order_by("-matching_price", "-created_at", "-pk")
        elif sort == "rating_high":
            profiles = profiles.order_by(
                F("average_rating").desc(nulls_last=True),
                "-review_count",
                "-created_at",
                "-pk",
            )
        else:
            profiles = profiles.order_by("-created_at", "-pk")
        page_obj = Paginator(profiles, 12).get_page(request.GET.get("page"))
        for profile in page_obj.object_list:
            profile.public_badges = public_badge_items(
                profile.valid_badges,
                profile.has_valid_identity,
            )

    return render(
        request,
        "tutors/search.html",
        {
            "form": form,
            "page_obj": page_obj,
            "querystring": querystring,
            "is_authenticated": request.user.is_authenticated,
        },
    )


@login_required
@require_POST
def toggle_favourite(request, tutor_id):
    tutor = get_object_or_404(
        TutorProfile.objects.publicly_visible(),
        pk=tutor_id,
    )
    if tutor.user_id == request.user.pk:
        return redirect("tutors:public_profile", public_id=tutor.public_id)

    action = request.POST.get("action")
    if action == "add":
        Favourite.objects.get_or_create(user=request.user, tutor=tutor)
    elif action == "remove":
        Favourite.objects.filter(user=request.user, tutor=tutor).delete()

    fallback_url = reverse("tutors:public_profile", args=(tutor.public_id,))
    next_url = request.POST.get("next", "")
    if url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect(fallback_url)


@login_required
def my_favourites(request):
    profiles = (
        TutorProfile.objects.publicly_visible()
        .filter(favourites__user=request.user)
        .select_related("user")
        .annotate(
            matching_price=Subquery(
                SubjectOffered.objects.filter(tutor_id=OuterRef("pk"))
                .order_by("price_per_hour", "pk")
                .values("price_per_hour")[:1],
            ),
        )
        .annotate(has_valid_identity=Exists(
            valid_badges_queryset("IDENTITY").filter(tutor_id=OuterRef("pk")),
        ))
        .prefetch_related(
            Prefetch(
                "badges",
                queryset=valid_badges_queryset().select_related("badge_type"),
                to_attr="valid_badges",
            ),
        )
        .order_by("-favourites__created_at", "-pk")
    )
    page_obj = Paginator(profiles, 12).get_page(request.GET.get("page"))
    for profile in page_obj.object_list:
        profile.public_badges = public_badge_items(
            profile.valid_badges,
            profile.has_valid_identity,
        )
        profile.is_favourite = True
    return render(
        request,
        "tutors/my_favourites.html",
        {"page_obj": page_obj},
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

    subject_offers = list(_subject_offers(profile))
    availability_slots = list(profile.availability_slots.all())
    return render(
        request,
        "tutors/edit_profile.html",
        {
            "form": form,
            "profile": profile,
            "preview_features": profile.teaching_features.filter(active=True),
            "education_entries": _education_entries(profile),
            "qualification_entries": _qualification_entries(profile),
            "earned_badges": get_public_badges(profile),
            **_subject_offer_display(subject_offers),
            "availability_grid": _availability_grid(availability_slots),
            "availability_is_set": bool(availability_slots),
        },
    )


@role_required(User.Role.TUTOR)
def edit_availability(request):
    profile = get_object_or_404(TutorProfile, user=request.user)
    if request.method == "POST":
        form = AvailabilityGridForm(request.POST)
        if form.is_valid():
            form.save(profile)
            messages.success(request, "Your weekly availability has been saved.")
            return redirect("tutors:edit_profile")
        availability_slots = []
    else:
        availability_slots = list(profile.availability_slots.all())
        form = AvailabilityGridForm(slots=availability_slots)

    return render(
        request,
        "tutors/availability_edit.html",
        {
            "form": form,
            "availability_grid": _availability_grid(
                availability_slots,
                form=form,
            ),
            "availability_help_text": AVAILABILITY_PERIOD_HELP_TEXT,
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


@role_required(User.Role.TUTOR)
def my_badges(request):
    profile = get_object_or_404(TutorProfile, user=request.user)
    badge_types = list(BadgeType.objects.all())
    applications = TutorBadge.objects.filter(tutor=profile).select_related(
        "badge_type",
    )
    latest_by_type = {}
    for application in applications:
        latest_by_type.setdefault(application.badge_type_id, application)
    badge_rows = [
        {
            "badge_type": badge_type,
            "application": latest_by_type.get(badge_type.pk),
        }
        for badge_type in badge_types
    ]
    return render(
        request,
        "tutors/my_badges.html",
        {"badge_rows": badge_rows},
    )


@role_required(User.Role.TUTOR)
def badge_application_add(request, badge_type_id):
    profile = get_object_or_404(TutorProfile, user=request.user)
    badge_type = get_object_or_404(BadgeType, pk=badge_type_id, active=True)
    if TutorBadge.objects.filter(
        tutor=profile,
        badge_type=badge_type,
        status=TutorBadge.Status.PENDING,
    ).exists():
        messages.info(request, "You already have a pending application for this badge.")
        return redirect("tutors:my_badges")

    if request.method == "POST":
        form = TutorBadgeApplicationForm(
            request.POST,
            request.FILES,
            tutor=profile,
            badge_type=badge_type,
        )
        if form.is_valid():
            try:
                with transaction.atomic():
                    application = form.save()
                    TutorBadgeAudit.objects.create(
                        tutor_badge=application,
                        application_id=application.pk,
                        tutor_profile_id=profile.pk,
                        badge_code=badge_type.code,
                        changed_by=request.user,
                        previous_status="NEW",
                        new_status=TutorBadge.Status.PENDING,
                        details={"event": "application_submitted"},
                    )
            except IntegrityError:
                form.add_error(
                    None,
                    "You already have a pending application for this badge.",
                )
            else:
                messages.success(request, "Badge application submitted.")
                return redirect("tutors:my_badges")
    else:
        form = TutorBadgeApplicationForm(tutor=profile, badge_type=badge_type)
    return render(
        request,
        "tutors/badge_application_form.html",
        {"form": form, "badge_type": badge_type},
    )


@role_required(User.Role.TUTOR)
def badge_application_withdraw(request, badge_id):
    profile = get_object_or_404(TutorProfile, user=request.user)
    application = get_object_or_404(
        TutorBadge,
        pk=badge_id,
        tutor=profile,
        status=TutorBadge.Status.PENDING,
    )
    if request.method == "POST":
        form = TutorBadgeWithdrawForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                application = get_object_or_404(
                    TutorBadge.objects.select_for_update(),
                    pk=application.pk,
                    tutor=profile,
                    status=TutorBadge.Status.PENDING,
                )
                TutorBadgeAudit.objects.create(
                    tutor_badge=application,
                    application_id=application.pk,
                    tutor_profile_id=profile.pk,
                    badge_code=application.badge_type.code,
                    changed_by=request.user,
                    previous_status=TutorBadge.Status.PENDING,
                    new_status="WITHDRAWN",
                    details={"event": "application_withdrawn"},
                )
                application.delete()
            messages.success(request, "Badge application withdrawn.")
            return redirect("tutors:my_badges")
    else:
        form = TutorBadgeWithdrawForm()
    return render(
        request,
        "tutors/badge_application_withdraw.html",
        {"form": form, "application": application},
    )


@role_required(User.Role.TUTOR)
def subject_offer_add(request):
    profile = get_object_or_404(TutorProfile, user=request.user)
    if request.method == "POST":
        form = SubjectOfferedForm(request.POST, tutor=profile)
        if form.is_valid():
            offer = form.save(commit=False)
            try:
                with transaction.atomic():
                    locked_profile = TutorProfile.objects.select_for_update().get(
                        pk=profile.pk,
                    )
                    offer.tutor = locked_profile
                    offer.save()
            except IntegrityError:
                form.add_error(
                    "level",
                    "You already offer this subject at this level.",
                )
            else:
                messages.success(request, "Subject offer added.")
                return redirect("tutors:edit_profile")
    else:
        form = SubjectOfferedForm(tutor=profile)
    return render(
        request,
        "tutors/subject_offer_form.html",
        {"form": form, "title": "Add subject offer"},
    )


@role_required(User.Role.TUTOR)
def subject_offer_edit(request, offer_id):
    profile = get_object_or_404(TutorProfile, user=request.user)
    offer = get_object_or_404(SubjectOffered, pk=offer_id, tutor=profile)
    if request.method == "POST":
        form = SubjectOfferedForm(request.POST, instance=offer, tutor=profile)
        if form.is_valid():
            try:
                with transaction.atomic():
                    form.save()
            except IntegrityError:
                form.add_error(
                    "level",
                    "You already offer this subject at this level.",
                )
            else:
                messages.success(request, "Subject offer updated.")
                return redirect("tutors:edit_profile")
    else:
        form = SubjectOfferedForm(instance=offer, tutor=profile)
    return render(
        request,
        "tutors/subject_offer_form.html",
        {"form": form, "title": "Edit subject offer"},
    )


@role_required(User.Role.TUTOR)
def subject_offer_delete(request, offer_id):
    profile = get_object_or_404(TutorProfile, user=request.user)
    offer = get_object_or_404(SubjectOffered, pk=offer_id, tutor=profile)
    if request.method == "POST":
        form = SubjectOfferedDeleteForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                locked_profile = TutorProfile.objects.select_for_update().get(
                    pk=profile.pk,
                )
                offer = get_object_or_404(
                    SubjectOffered.objects.select_for_update(),
                    pk=offer.pk,
                    tutor=locked_profile,
                )
                offer.delete()
                unpublishes_profile = (
                    locked_profile.is_published
                    and not locked_profile.subject_offers.exists()
                )
                if unpublishes_profile:
                    locked_profile.is_published = False
                    locked_profile.save(
                        update_fields=("is_published", "updated_at"),
                    )
            messages.success(request, "Subject offer deleted.")
            return redirect("tutors:edit_profile")
    else:
        form = SubjectOfferedDeleteForm()
    unpublishes_profile = (
        profile.is_published and profile.subject_offers.count() == 1
    )
    return render(
        request,
        "tutors/subject_offer_confirm_delete.html",
        {
            "form": form,
            "offer": offer,
            "unpublishes_profile": unpublishes_profile,
        },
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


def download_badge_evidence(request, badge_id):
    if (
        not request.user.is_active
        or not request.user.is_staff
        or not (
            request.user.has_perm("tutors.view_tutorbadge")
            or request.user.has_perm("tutors.review_badges")
        )
    ):
        raise PermissionDenied
    application = get_object_or_404(TutorBadge, pk=badge_id)
    evidence = application.evidence
    if not evidence or not evidence.storage.exists(evidence.name):
        raise Http404
    extension = PurePosixPath(evidence.name).suffix
    return FileResponse(
        evidence.open("rb"),
        as_attachment=True,
        filename=f"badge-{application.pk}{extension}",
    )


@login_not_required
def public_profile(request, public_id):
    profiles = TutorProfile.objects.publicly_visible().select_related("user").prefetch_related(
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
        Prefetch(
            "subject_offers",
            queryset=SubjectOffered.objects.select_related("subject").order_by(
                "subject__name",
                "level",
                "pk",
            ),
        ),
        Prefetch(
            "availability_slots",
            queryset=AvailabilitySlot.objects.order_by("day", "period"),
        ),
    )
    profiles = annotate_public_review_stats(profiles)
    if request.user.is_authenticated:
        favourite_rows = Favourite.objects.filter(
            user=request.user,
            tutor_id=OuterRef("pk"),
        )
        profiles = profiles.annotate(is_favourite=Exists(favourite_rows))
    else:
        profiles = profiles.annotate(is_favourite=Value(False))
    profile = get_object_or_404(profiles, public_id=public_id)
    subject_offers = list(profile.subject_offers.all())
    availability_slots = list(profile.availability_slots.all())
    subject_offer_context = _subject_offer_display(subject_offers)
    public_reviews = Q(
        hidden=False,
        reviewer__is_active=True,
        reviewer__is_suspended=False,
    )
    reviews = Review.objects.filter(tutor=profile).filter(public_reviews)
    own_review = None
    can_review = False
    review_form = None
    if request.user.is_authenticated:
        own_review = Review.objects.filter(
            tutor=profile,
            reviewer=request.user,
        ).first()
        reviews = Review.objects.filter(tutor=profile).filter(
            public_reviews | Q(reviewer=request.user),
        )
        can_review = may_review_tutor(request.user, profile)
        if can_review:
            if own_review is None:
                review_form = ReviewForm()
            else:
                review_form = ReviewForm(
                    initial={
                        "rating": own_review.rating,
                        "text": own_review.text,
                    },
                )
    viewer_reactions = (
        Reaction.objects.filter(user_id=request.user.pk)
        if request.user.is_authenticated
        else Reaction.objects.none()
    )
    comment_visibility = Q(hidden=False)
    if request.user.is_authenticated:
        if request.user.is_active and request.user.is_staff:
            comment_visibility = Q()
        else:
            comment_visibility |= (
                Q(author=request.user)
                | Q(review__reviewer=request.user)
                | Q(review__tutor__user=request.user)
            )
    visible_review_comments = (
        CommunityComment.objects.filter(
            comment_visibility,
            review__isnull=False,
        )
        .select_related(
            "author",
            "author__student_profile",
            "parent",
            "parent__author",
            "parent__author__student_profile",
            "review__reviewer",
            "review__tutor__user",
        )
        .annotate(
            like_count=Count(
                "reactions",
                filter=Q(reactions__reaction=Reaction.Kind.LIKE),
            ),
            dislike_count=Count(
                "reactions",
                filter=Q(reactions__reaction=Reaction.Kind.DISLIKE),
            ),
        )
        .prefetch_related(
            Prefetch(
                "reactions",
                queryset=viewer_reactions,
                to_attr="viewer_reactions",
            )
        )
    )
    reviews = reviews.select_related(
        "reviewer",
        "reviewer__student_profile",
    ).annotate(
        like_count=Count(
            "reactions",
            filter=Q(reactions__reaction=Reaction.Kind.LIKE),
        ),
        dislike_count=Count(
            "reactions",
            filter=Q(reactions__reaction=Reaction.Kind.DISLIKE),
        ),
    ).order_by("-created_at", "-pk").prefetch_related(
        Prefetch(
            "reactions",
            queryset=viewer_reactions,
            to_attr="viewer_reactions",
        ),
        Prefetch(
            "comments",
            queryset=visible_review_comments,
            to_attr="visible_comments",
        ),
    )
    review_page = Paginator(reviews, 10).get_page(
        request.GET.get("reviews_page"),
    )
    for review in review_page.object_list:
        review.viewer_reaction = next(iter(review.viewer_reactions), None)
        for comment in review.visible_comments:
            comment.viewer_reaction = next(iter(comment.viewer_reactions), None)
    can_comment = (
        request.user.is_authenticated
        and request.user.is_active
        and not request.user.is_suspended
        and can_interact(request.user)
    )
    return render(
        request,
        "tutors/public_profile.html",
        {
            "profile": profile,
            "earned_badges": get_public_badges(profile),
            **subject_offer_context,
            "availability_grid": _availability_grid(availability_slots),
            "availability_is_set": bool(availability_slots),
            "reviews": review_page,
            "own_review": own_review,
            "review_form": review_form,
            "can_review": can_review,
            "comment_form": CommentForm(),
            "can_comment": can_comment,
            "can_react": can_comment,
        },
    )
