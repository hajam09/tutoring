from datetime import timedelta

from django.core.management.base import BaseCommand
from django.urls import reverse
from django.utils import timezone

from bookings.models import Lesson
from notifications.models import Notification
from notifications.services import notify_users, student_event_recipients


class Command(BaseCommand):
    help = "Send idempotent notifications for lessons about 24 hours away."

    def handle(self, *args, **options):
        now = timezone.now()
        lessons = (
            Lesson.objects.filter(
                status=Lesson.Status.CONFIRMED,
                start_at__gte=now + timedelta(hours=23, minutes=45),
                start_at__lt=now + timedelta(hours=24),
            )
            .select_related(
                "tutor__user",
                "student__student_profile",
                "booked_by",
            )
            .order_by("pk")
        )
        count = 0
        for lesson in lessons:
            notify_users(
                recipients=student_event_recipients(
                    lesson.student,
                    lesson.tutor.user,
                ),
                notification_type=Notification.Type.LESSON_REMINDER,
                safe_link=reverse(
                    "bookings:lesson_detail",
                    args=(lesson.pk,),
                ),
                dedupe_key=f"lesson:{lesson.pk}:reminder:24h",
            )
            count += 1
        self.stdout.write(
            self.style.SUCCESS(f"Queued reminders for {count} lesson(s).")
        )
