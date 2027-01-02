from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db import IntegrityError


class Command(BaseCommand):
    help = 'Create a sample administrator account.'

    def handle(self, *args, **kwargs):
        User = get_user_model()
        email = 'django.admin@example.com'

        try:
            user = User.objects.create_superuser(
                email=email,
                password='admin',
                first_name='Django',
                last_name='Admin',
                is_active=True,
            )
        except IntegrityError:
            self.stdout.write(
                self.style.WARNING('Sample admin already exists.')
            )
            return

        self.stdout.write(
            self.style.SUCCESS(f'Created sample admin account: {user.email}')
        )
