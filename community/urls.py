from django.urls import path

from . import views

app_name = "community"

urlpatterns = [
    path("contact/", views.contact_us, name="contact"),
    path(
        "tutors/<uuid:public_id>/questions/",
        views.tutor_questions,
        name="tutor_questions",
    ),
    path(
        "tutors/<uuid:public_id>/reviews/",
        views.submit_review_view,
        name="submit_review",
    ),
    path(
        "report/tutor/<uuid:public_id>/",
        views.report_tutor,
        name="report_tutor",
    ),
    path(
        "report/question/<int:question_id>/",
        views.report_question,
        name="report_question",
    ),
    path(
        "report/review/<int:review_id>/",
        views.report_review,
        name="report_review",
    ),
    path(
        "report/comment/<int:comment_id>/",
        views.report_comment,
        name="report_comment",
    ),
    path(
        "comments/<int:comment_id>/delete/",
        views.delete_comment_view,
        name="delete_comment",
    ),
    path(
        "reviews/<int:review_id>/edit/",
        views.edit_review_view,
        name="edit_review",
    ),
    path(
        "reviews/<int:review_id>/delete/",
        views.delete_review_view,
        name="delete_review",
    ),
    path(
        "reviews/<int:review_id>/comments/",
        views.add_review_comment_view,
        name="add_review_comment",
    ),
    path(
        "reactions/<str:target_type>/<int:target_id>/",
        views.toggle_reaction_view,
        name="toggle_reaction",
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
