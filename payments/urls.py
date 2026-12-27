from django.urls import path

from . import views

app_name = "payments"

urlpatterns = [
    path("", views.payment_list, name="list"),
    path("earnings/", views.tutor_earnings, name="earnings"),
    path(
        "entries/<int:entry_id>/receipt/",
        views.receipt_download,
        name="receipt",
    ),
    path("checkout/<int:lesson_id>/", views.checkout_lesson, name="checkout"),
    path("checkout/return/", views.checkout_return, name="return"),
    path("webhook/stripe/", views.stripe_webhook, name="stripe_webhook"),
    path(
        "stripe-checkouts/<int:checkout_id>/refund/",
        views.stripe_refund_view,
        name="stripe_refund",
    ),
    path("<int:lesson_id>/record/", views.record_payment_view, name="record"),
    path("<int:lesson_id>/refund/", views.refund_payment_view, name="refund"),
    path(
        "entries/<int:entry_id>/reverse/",
        views.reverse_payment_view,
        name="reverse",
    ),
]
