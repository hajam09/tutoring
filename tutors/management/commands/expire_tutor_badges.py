from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from tutors.models import TutorBadge, TutorBadgeAudit


class Command(BaseCommand):
    help = "Mark approved tutor badges past their expiry date as expired."

    def handle(self, *args, **options):
        today = timezone.localdate()
        expired_ids = list(
            TutorBadge.objects.filter(
                status=TutorBadge.Status.APPROVED,
                expires_on__lt=today,
            ).values_list("pk", flat=True)
        )
        changed_count = 0
        reason = "Automatically expired after the recorded recheck date."
        for badge_id in expired_ids:
            with transaction.atomic():
                badge = (
                    TutorBadge.objects.select_for_update()
                    .filter(
                        pk=badge_id,
                        status=TutorBadge.Status.APPROVED,
                        expires_on__lt=today,
                    )
                    .first()
                )
                if badge is None:
                    continue
                badge.status = TutorBadge.Status.EXPIRED
                badge.evidence = None
                badge.save(
                    update_fields=(
                        "status",
                        "evidence",
                        "updated_at",
                    ),
                )
                TutorBadgeAudit.objects.create(
                    tutor_badge=badge,
                    application_id=badge.pk,
                    tutor_profile_id=badge.tutor_id,
                    badge_code=badge.badge_type.code,
                    previous_status=TutorBadge.Status.APPROVED,
                    new_status=TutorBadge.Status.EXPIRED,
                    reason=reason,
                    details={"expired_by_command": True},
                )
                changed_count += 1
        self.stdout.write(f"Expired {changed_count} tutor badge(s).")
