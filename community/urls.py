from django.urls import path

from . import views

app_name = "community"

urlpatterns = [
    path(
        "report/tutor/<uuid:public_id>/",
        views.report_tutor,
        name="report_tutor",
    ),
    path(
        "report/person/<int:user_id>/",
        views.report_person,
        name="report_person",
    ),
    path("staff/reports/", views.staff_reports, name="staff_reports"),
    path(
        "staff/profiles/<int:profile_id>/hide/",
        views.moderate_tutor_profile,
        name="hide_profile",
    ),
    path(
        "staff/accounts/<int:user_id>/<str:action>/",
        views.moderate_account,
        name="moderate_account",
    ),
]
