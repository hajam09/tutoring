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
    path("<uuid:public_id>/", views.public_profile, name="public_profile"),
]
