import os

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Create a sample administrator account."

    def handle(self, *args, **kwargs):
        user_model = get_user_model()
        email = "admin@example.com"

        if user_model.objects.filter(email__iexact=email).exists():
            self.stdout.write(self.style.WARNING("Sample admin already exists."))
            return

        password = os.environ.get("SAMPLE_ADMIN_PASSWORD")
        if not password:
            raise CommandError(
                "Set SAMPLE_ADMIN_PASSWORD to create the sample admin account."
            )

        user = user_model.objects.create_superuser(
            email=email,
            password=password,
            first_name="Sample",
            last_name="Admin",
            is_active=True,
        )
        self.stdout.write(
            self.style.SUCCESS(f"Created sample admin account: {user.email}")
        )
