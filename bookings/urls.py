from django.urls import path

from . import views

app_name = "bookings"

urlpatterns = [
    path(
        "request/<uuid:tutor_public_id>/",
        views.request_lesson,
        name="request_lesson",
    ),
    path(
        "<int:lesson_id>/",
        views.lesson_detail,
        name="lesson_detail",
    ),
]
