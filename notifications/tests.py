import smtplib
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import ParentLink
from bookings.models import Lesson
from tutors.models import Subject, TeachingLevel
from accounts.data_protection import _anonymize_user, _user_export

from .models import Notification
from .services import (
    current_parent_recipients,
    notify_users,
    student_event_recipients,
)

User = get_user_model()


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    SITE_URL="https://tutoring.example",
)
class NotificationDeliveryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="notification.user@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )

    def notify(self, notification_type, event_key, recipients=None):
        return notify_users(
            recipients=recipients or (self.user,),
            notification_type=notification_type,
            safe_link=reverse("accounts:dashboard"),
            dedupe_key=event_key,
        )

    def test_delivery_is_after_commit_deduplicated_and_contains_no_event_data(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.notify(
                Notification.Type.PAYMENT_RECEIVED,
                "payment:7:received",
                recipients=(self.user, self.user),
            )
            self.notify(
                Notification.Type.PAYMENT_RECEIVED,
                "payment:7:received",
            )

        self.assertEqual(Notification.objects.filter(recipient=self.user).count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("https://tutoring.example/notifications/", mail.outbox[0].body)
        self.assertNotIn(self.user.email, mail.outbox[0].body)
        self.assertNotIn("payment:7", mail.outbox[0].body)
        self.assertNotIn("lesson date", mail.outbox[0].body.lower())

    def test_nonessential_email_preference_and_essential_cancellation(self):
        self.user.email_notifications_enabled = False
        self.user.save(update_fields=("email_notifications_enabled", "updated_at"))
        with self.captureOnCommitCallbacks(execute=True):
            self.notify(
                Notification.Type.PAYMENT_RECEIVED,
                "payment:8:received",
            )
        self.assertEqual(Notification.objects.count(), 1)
        self.assertEqual(mail.outbox, [])

        with self.captureOnCommitCallbacks(execute=True):
            self.notify(
                Notification.Type.LESSON_CANCELLED,
                "lesson:8:cancelled",
            )
        self.assertEqual(Notification.objects.count(), 2)
        self.assertEqual(len(mail.outbox), 1)

        with self.captureOnCommitCallbacks(execute=True):
            self.notify(
                Notification.Type.PARENT_LINK_DECIDED,
                "parent-link:8:decided",
            )
        self.assertEqual(Notification.objects.count(), 3)
        self.assertEqual(len(mail.outbox), 2)

    def test_failed_email_does_not_remove_the_notification_or_raise(self):
        with patch(
            "notifications.services.EmailMessage.send",
            side_effect=smtplib.SMTPException("mail unavailable"),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                self.notify(
                    Notification.Type.SAFEGUARDING_REPORT,
                    "report:9:safeguarding",
                )
        self.assertEqual(Notification.objects.count(), 1)
        self.assertEqual(Notification.objects.get().type, Notification.Type.SAFEGUARDING_REPORT)

    def test_external_notification_links_are_rejected(self):
        with self.assertRaises(ValidationError):
            Notification.objects.create(
                recipient=self.user,
                type=Notification.Type.LESSON_REQUESTED,
                safe_link="https://evil.example/",
            )


class NotificationRecipientTests(TestCase):
    def setUp(self):
        self.student = User.objects.create_user(
            email="notification.minor@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        self.student.student_profile.date_of_birth = (
            timezone.localdate() - timedelta(days=12 * 365)
        )
        self.student.student_profile.save(update_fields=("date_of_birth",))
        self.parent = User.objects.create_user(
            email="notification.parent@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        self.link = ParentLink.objects.create(
            student=self.student,
            parent=self.parent,
            status=ParentLink.Status.APPROVED,
            decided_at=timezone.now(),
        )

    def test_current_parent_is_deduplicated_and_ended_parent_is_excluded(self):
        self.assertEqual(current_parent_recipients(self.student), [self.parent])
        recipients = student_event_recipients(self.student, self.parent, self.parent)
        self.assertEqual({user.pk for user in recipients}, {self.student.pk, self.parent.pk})

        self.link.status = ParentLink.Status.ENDED
        self.link.ended_at = timezone.now()
        self.link.save(update_fields=("status", "ended_at", "updated_at"))
        self.assertEqual(current_parent_recipients(self.student), [])
        self.assertEqual(
            {user.pk for user in student_event_recipients(self.student)},
            {self.student.pk},
        )

    def test_adult_student_does_not_notify_parent_without_current_minor_access(self):
        self.student.student_profile.date_of_birth = (
            timezone.localdate() - timedelta(days=19 * 365)
        )
        self.student.student_profile.save(update_fields=("date_of_birth",))
        self.assertEqual(current_parent_recipients(self.student), [])


class NotificationViewTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="notification.owner@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
        )
        self.other_user = User.objects.create_user(
            email="notification.other@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
        )
        self.notification = Notification.objects.create(
            recipient=self.user,
            type=Notification.Type.LESSON_REQUESTED,
            safe_link=reverse("accounts:dashboard"),
        )
        self.other_notification = Notification.objects.create(
            recipient=self.other_user,
            type=Notification.Type.LESSON_CANCELLED,
            safe_link=reverse("accounts:dashboard"),
        )

    def test_inbox_is_private_and_read_action_is_post_only_and_repeatable(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("notifications:list"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["unread_count"], 1)
        self.assertContains(response, "Lesson requested")
        self.assertContains(response, "Unread")
        self.assertContains(response, "Mark as read and open")
        self.assertContains(response, 'class="surface-panel notification-item is-unread"')
        self.assertNotContains(response, "Lesson cancelled")
        self.assertEqual(
            response.headers["Cache-Control"],
            "private, no-store",
        )

        read_url = reverse(
            "notifications:mark_read",
            args=(self.notification.pk,),
        )
        self.assertEqual(self.client.get(read_url).status_code, 405)
        self.assertEqual(self.client.post(read_url).status_code, 302)
        self.notification.refresh_from_db()
        first_read_at = self.notification.read_at
        self.assertIsNotNone(first_read_at)
        self.assertEqual(self.client.post(read_url).status_code, 302)
        self.notification.refresh_from_db()
        self.assertEqual(self.notification.read_at, first_read_at)
        response = self.client.get(reverse("notifications:list"))
        self.assertContains(response, "Read")
        self.assertContains(response, "Open notification")
        self.assertNotContains(response, "Mark as read and open")

        other_url = reverse(
            "notifications:mark_read",
            args=(self.other_notification.pk,),
        )
        self.assertEqual(self.client.post(other_url).status_code, 404)

    def test_empty_inbox_shows_a_clear_empty_state(self):
        self.client.force_login(self.user)
        self.notification.delete()

        response = self.client.get(reverse("notifications:list"))

        self.assertContains(response, "You're all caught up")
        self.assertContains(response, "New notifications will appear here.")

    def test_user_can_disable_nonessential_emails(self):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("notifications:preferences"),
            {"email_notifications_enabled": ""},
        )
        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.assertFalse(self.user.email_notifications_enabled)

    def test_email_preferences_explain_nonessential_and_always_sent_emails(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("notifications:preferences"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Email me about non-essential updates")
        self.assertContains(response, "Clear this option to stop non-essential")
        self.assertContains(response, "Parent-link updates")
        self.assertContains(response, "Lesson cancellation notices")
        self.assertContains(response, "Safeguarding reports")
        self.assertContains(response, "Back to notifications")
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")

    def test_export_includes_notifications_and_anonymization_removes_them(self):
        exported = _user_export(self.user)
        self.assertEqual(
            [item["type"] for item in exported["notifications"]],
            [Notification.Type.LESSON_REQUESTED],
        )

        _anonymize_user(self.user)
        self.assertFalse(
            Notification.objects.filter(recipient=self.user).exists()
        )


class LessonReminderTests(TestCase):
    def test_command_is_idempotent_for_a_confirmed_lesson(self):
        tutor_user = User.objects.create_user(
            email="reminder.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
        )
        student = User.objects.create_user(
            email="reminder.student@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
        )
        subject = Subject.objects.create(name="Reminder subject")
        lesson = Lesson.objects.create(
            tutor=tutor_user.tutor_profile,
            student=student,
            booked_by=student,
            subject=subject,
            level=TeachingLevel.GCSE,
            start_at=timezone.now() + timedelta(hours=23, minutes=55),
            duration_minutes=60,
            price_per_hour=Decimal("40.00"),
            amount=Decimal("40.00"),
            status=Lesson.Status.CONFIRMED,
        )

        with self.captureOnCommitCallbacks(execute=True):
            call_command("send_lesson_reminders", verbosity=0)
            call_command("send_lesson_reminders", verbosity=0)

        self.assertEqual(
            Notification.objects.filter(type=Notification.Type.LESSON_REMINDER).count(),
            2,
        )
        self.assertEqual(
            set(
                Notification.objects.filter(
                    type=Notification.Type.LESSON_REMINDER,
                ).values_list("recipient_id", flat=True)
            ),
            {tutor_user.pk, student.pk},
        )
        self.assertTrue(
            Notification.objects.filter(
                dedupe_key__startswith=f"lesson:{lesson.pk}:reminder:24h"
            ).exists()
        )
