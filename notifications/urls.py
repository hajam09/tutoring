from django.urls import path

from . import views

app_name = "notifications"

urlpatterns = [
    path("", views.notification_list, name="list"),
    path("<int:notification_id>/read/", views.mark_notification_read, name="mark_read"),
    path("preferences/", views.email_preferences, name="preferences"),
]
