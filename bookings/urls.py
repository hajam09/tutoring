from django.urls import path

from . import views

app_name = "bookings"

urlpatterns = [
    path("requests/", views.lesson_requests, name="lesson_requests"),
    path(
        "requests/<int:lesson_id>/<str:decision>/",
        views.respond_to_lesson,
        name="respond_to_lesson",
    ),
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
