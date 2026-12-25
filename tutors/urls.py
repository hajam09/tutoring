from django.urls import path

from . import views

app_name = "tutors"

urlpatterns = [
    path("profile/edit/", views.edit_profile, name="edit_profile"),
    path("<uuid:public_id>/", views.public_profile, name="public_profile"),
]
