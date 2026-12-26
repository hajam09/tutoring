from django.urls import path

from . import views

app_name = "payments"

urlpatterns = [
    path("", views.payment_list, name="list"),
    path("<int:lesson_id>/record/", views.record_payment_view, name="record"),
    path("<int:lesson_id>/refund/", views.refund_payment_view, name="refund"),
    path(
        "entries/<int:entry_id>/reverse/",
        views.reverse_payment_view,
        name="reverse",
    ),
]
