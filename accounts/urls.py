from django.contrib.auth import views as auth_views
from django.urls import path, reverse_lazy

from . import views

app_name = "accounts"

urlpatterns = [
    path(
        "login/",
        auth_views.LoginView.as_view(template_name="accounts/login.html"),
        name="login",
    ),
    path(
        "logout/",
        auth_views.LogoutView.as_view(next_page=reverse_lazy("home")),
        name="logout",
    ),
    path(
        "password-change/",
        auth_views.PasswordChangeView.as_view(
            template_name="accounts/password_change.html",
            success_url=reverse_lazy("accounts:password_change_done"),
        ),
        name="password_change",
    ),
    path(
        "password-change/done/",
        auth_views.PasswordChangeDoneView.as_view(
            template_name="accounts/password_change_done.html"
        ),
        name="password_change_done",
    ),
    path(
        "password-reset/",
        auth_views.PasswordResetView.as_view(
            template_name="accounts/password_reset.html",
            email_template_name="accounts/password_reset_email.txt",
            subject_template_name="accounts/password_reset_subject.txt",
            success_url=reverse_lazy("accounts:password_reset_done"),
        ),
        name="password_reset",
    ),
    path(
        "password-reset/done/",
        auth_views.PasswordResetDoneView.as_view(
            template_name="accounts/password_reset_done.html"
        ),
        name="password_reset_done",
    ),
    path(
        "reset/<uidb64>/<token>/",
        auth_views.PasswordResetConfirmView.as_view(
            template_name="accounts/password_reset_confirm.html",
            success_url=reverse_lazy("accounts:password_reset_complete"),
        ),
        name="password_reset_confirm",
    ),
    path(
        "password-reset/complete/",
        auth_views.PasswordResetCompleteView.as_view(
            template_name="accounts/password_reset_complete.html"
        ),
        name="password_reset_complete",
    ),
    path("register/", views.register, name="register"),
    path("register-child/", views.register_child, name="register_child"),
    path(
        "child/setup/<uidb64>/<token>/",
        views.set_child_password,
        name="set_child_password",
    ),
    path(
        "child/<int:child_id>/resend-setup/",
        views.resend_child_setup_email,
        name="resend_child_setup_email",
    ),
    path("profile/", views.profile, name="profile"),
    path("terms/", views.terms_page, name="terms"),
    path("privacy/", views.privacy_page, name="privacy"),
    path(
        "legal-acceptance/",
        views.accept_legal,
        name="accept_legal",
    ),
    path(
        "legal-acceptance/child-required/",
        views.child_legal_required,
        name="child_legal_required",
    ),
    path(
        "legal-acceptance/children/<int:child_id>/",
        views.accept_child_legal,
        name="accept_child_legal",
    ),
    path("data-export/", views.export_data, name="export_data"),
    path(
        "deletion-request/",
        views.request_deletion,
        name="request_deletion",
    ),
    path(
        "deletion-request/<int:request_id>/review/",
        views.review_deletion_request_view,
        name="review_deletion_request",
    ),
    path(
        "children/<int:child_id>/withdraw-consent/",
        views.withdraw_child_consent_view,
        name="withdraw_child_consent",
    ),
    path(
        "profile-pictures/<int:user_id>/",
        views.profile_picture,
        name="profile_picture",
    ),
    path("check-email/", views.check_email, name="check_email"),
    path("verify/<str:token>/", views.verify_email, name="verify_email"),
    path("resend-verification/", views.resend_verification, name="resend_verification"),
    path("dashboard/", views.dashboard_redirect, name="dashboard"),
    path(
        "dashboard/tutor/",
        views.TutorDashboardView.as_view(),
        name="tutor_dashboard",
    ),
    path(
        "dashboard/student/",
        views.StudentDashboardView.as_view(),
        name="student_dashboard",
    ),
    path(
        "dashboard/parent/",
        views.ParentDashboardView.as_view(),
        name="parent_dashboard",
    ),
    path(
        "dashboard/parent/children/<uuid:profile_uuid>/",
        views.parent_child_detail,
        name="parent_child_detail",
    ),
    path(
        "parent-link-code/regenerate/confirm/",
        views.confirm_parent_link_code_regeneration,
        name="confirm_parent_link_code_regeneration",
    ),
    path(
        "parent-link-code/regenerate/",
        views.regenerate_parent_link_code,
        name="regenerate_parent_link_code",
    ),
    path(
        "parent-links/request/",
        views.request_parent_link_view,
        name="request_parent_link",
    ),
    path(
        "parent-links/<int:link_id>/cancel/",
        views.cancel_parent_link_view,
        name="cancel_parent_link",
    ),
    path(
        "parent-links/<int:link_id>/student-end/",
        views.student_end_parent_link_view,
        name="student_end_parent_link",
    ),
    path(
        "parent-links/<int:link_id>/keep/",
        views.keep_parent_access_view,
        name="keep_parent_access",
    ),
    path(
        "parent-links/<int:link_id>/parent-end/",
        views.parent_end_parent_link_view,
        name="parent_end_parent_link",
    ),
    path(
        "parent-links/<int:link_id>/<str:decision>/",
        views.decide_parent_link_view,
        name="decide_parent_link",
    ),
]
