from django.conf import settings
from django.core.mail import EmailMessage
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from accounts.models import ParentLink


class Command(BaseCommand):
    help = "Email both parties once when an approved parent link lapses at 18."

    def handle(self, *args, **options):
        candidate_ids = (
            ParentLink.objects.filter(
                status=ParentLink.Status.APPROVED,
                adult_consent_at__isnull=True,
                adult_lapse_notified_at__isnull=True,
            )
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        notified_count = 0

        for link_id in candidate_ids.iterator():
            with transaction.atomic():
                link = (
                    ParentLink.objects.select_for_update()
                    .select_related(
                        "student",
                        "student__student_profile",
                        "parent",
                    )
                    .filter(
                        pk=link_id,
                        status=ParentLink.Status.APPROVED,
                        adult_consent_at__isnull=True,
                        adult_lapse_notified_at__isnull=True,
                    )
                    .first()
                )
                if link is None or link.student.student_profile.is_minor:
                    continue

                message = EmailMessage(
                    subject="Parent access has lapsed",
                    body=(
                        f"The parent link between {link.student.get_full_name()} "
                        f"and {link.parent.get_full_name()} has lapsed because "
                        "the student is now 18 or over. Parent access has ended. "
                        "The student can keep read-only access from their "
                        "dashboard or end the link."
                    ),
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    to=[link.student.email],
                    bcc=[link.parent.email],
                )
                if message.send(fail_silently=False) != 1:
                    raise CommandError(
                        f"Could not send lapse notification for link {link.pk}."
                    )

                link.adult_lapse_notified_at = timezone.now()
                link.save(update_fields=("adult_lapse_notified_at", "updated_at"))
                notified_count += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"Sent lapse notifications for {notified_count} parent link(s)."
            )
        )
