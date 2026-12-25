from django.urls import path

from . import views

app_name = "tutors"

urlpatterns = [
    path("profile/edit/", views.edit_profile, name="edit_profile"),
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
    path(
        "staff/qualifications/<int:qualification_id>/certificate/",
        views.download_qualification_certificate,
        name="qualification_certificate",
    ),
    path("<uuid:public_id>/", views.public_profile, name="public_profile"),
]
