from django.apps import apps
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.test import RequestFactory, SimpleTestCase


class AdminRegistrationTests(SimpleTestCase):
    def test_every_project_model_is_registered(self):
        project_apps = {
            "accounts",
            "bookings",
            "community",
            "notifications",
            "payments",
            "tutors",
        }
        unregistered = [
            model._meta.label
            for model in apps.get_models()
            if model._meta.app_label in project_apps
            and not model._meta.abstract
            and not model._meta.proxy
            and model not in admin.site._registry
        ]

        self.assertEqual(unregistered, [])

    def test_private_conversation_models_are_not_directly_viewable_in_admin(self):
        request = RequestFactory().get("/admin/")
        request.user = get_user_model()(
            is_active=True,
            is_staff=True,
            is_superuser=True,
        )

        private_models = (
            apps.get_model("community", "Conversation"),
            apps.get_model("community", "Message"),
        )
        for model in private_models:
            model_admin = admin.site._registry[model]
            self.assertFalse(model_admin.has_view_permission(request))
