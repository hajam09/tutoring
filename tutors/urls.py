from django.urls import path

from . import views

app_name = "tutors"

urlpatterns = [
    path("", views.search_tutors, name="search"),
    path("favourites/", views.my_favourites, name="my_favourites"),
    path(
        "<int:tutor_id>/favourite/",
        views.toggle_favourite,
        name="toggle_favourite",
    ),
    path("profile/edit/", views.edit_profile, name="edit_profile"),
    path(
        "profile/availability/edit/",
        views.edit_availability,
        name="edit_availability",
    ),
    path("profile/education/add/", views.education_add, name="education_add"),
    path(
        "profile/education/<int:education_id>/edit/",
        views.education_edit,
        name="education_edit",
    ),
    path(
        "profile/education/<int:education_id>/delete/",
        views.education_delete,
        name="education_delete",
    ),
    path(
        "profile/qualifications/add/",
        views.qualification_add,
        name="qualification_add",
    ),
    path(
        "profile/qualifications/<int:qualification_id>/edit/",
        views.qualification_edit,
        name="qualification_edit",
    ),
    path(
        "profile/qualifications/<int:qualification_id>/delete/",
        views.qualification_delete,
        name="qualification_delete",
    ),
    path("profile/badges/", views.my_badges, name="my_badges"),
    path(
        "profile/badges/<int:badge_type_id>/apply/",
        views.badge_application_add,
        name="badge_application_add",
    ),
    path(
        "profile/badges/<int:badge_id>/withdraw/",
        views.badge_application_withdraw,
        name="badge_application_withdraw",
    ),
    path(
        "profile/subject-offers/add/",
        views.subject_offer_add,
        name="subject_offer_add",
    ),
    path(
        "profile/subject-offers/<int:offer_id>/edit/",
        views.subject_offer_edit,
        name="subject_offer_edit",
    ),
    path(
        "profile/subject-offers/<int:offer_id>/delete/",
        views.subject_offer_delete,
        name="subject_offer_delete",
    ),
    path(
        "staff/qualifications/<int:qualification_id>/certificate/",
        views.download_qualification_certificate,
        name="qualification_certificate",
    ),
    path(
        "staff/badges/<int:badge_id>/evidence/",
        views.download_badge_evidence,
        name="badge_evidence",
    ),
    path("<uuid:public_id>/", views.public_profile, name="public_profile"),
]
