from django.core.management.base import BaseCommand
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from accounts.models import ParentLink
from notifications.models import Notification
from notifications.services import notify_users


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

                event_key = f"parent-link:{link.pk}:lapsed"
                notify_users(
                    recipients=(link.student,),
                    notification_type=Notification.Type.PARENT_LINK_LAPSED,
                    safe_link=reverse("accounts:student_dashboard"),
                    dedupe_key=f"{event_key}:student",
                )
                notify_users(
                    recipients=(link.parent,),
                    notification_type=Notification.Type.PARENT_LINK_LAPSED,
                    safe_link=reverse("accounts:parent_dashboard"),
                    dedupe_key=f"{event_key}:parent",
                )

                link.adult_lapse_notified_at = timezone.now()
                link.save(update_fields=("adult_lapse_notified_at", "updated_at"))
                notified_count += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"Sent lapse notifications for {notified_count} parent link(s)."
            )
        )
