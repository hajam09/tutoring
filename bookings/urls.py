from django.urls import path

from . import views

app_name = "bookings"

urlpatterns = [
    path("schedule/", views.my_schedule, name="my_schedule"),
    path("mine/", views.my_lessons, name="my_lessons"),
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
        "<int:lesson_id>/cancel/",
        views.cancel_lesson_view,
        name="cancel_lesson",
    ),
    path(
        "<int:lesson_id>/reschedule/",
        views.reschedule_lesson_view,
        name="reschedule_lesson",
    ),
    path(
        "reschedules/<int:reschedule_id>/<str:decision>/",
        views.decide_reschedule_view,
        name="decide_reschedule",
    ),
    path(
        "reschedules/<int:reschedule_id>/withdraw/",
        views.withdraw_reschedule_view,
        name="withdraw_reschedule",
    ),
    path(
        "<int:lesson_id>/outcome/",
        views.lesson_outcome_view,
        name="lesson_outcome",
    ),
    path(
        "<int:lesson_id>/",
        views.lesson_detail,
        name="lesson_detail",
    ),
]
