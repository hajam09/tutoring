from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.data_protection import _anonymize_user, _user_export
from accounts.models import ParentLink
from bookings.models import Lesson
from notifications.models import Notification
from tutors.models import BadgeType, Subject, TeachingLevel, TutorBadge

from .models import (
    Conversation,
    Message,
    Report,
    StaffConversationAccessAudit,
)
from .services import (
    MessagingError,
    get_or_create_conversation,
    send_message,
)

User = get_user_model()


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class MessagingTests(TestCase):
    def setUp(self):
        self.tutor_user = User.objects.create_user(
            email="message.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            first_name="Taylor",
            last_name="Tutor",
            email_verified_at=timezone.now(),
        )
        self.tutor = self.tutor_user.tutor_profile
        self.tutor.is_published = True
        self.tutor.save(update_fields=("is_published", "updated_at"))
        self.student = self.create_student(
            "message.student@example.com",
            timezone.localdate() - timedelta(days=20 * 365),
        )
        self.minor = self.create_student(
            "message.minor@example.com",
            timezone.localdate() - timedelta(days=16 * 365),
        )
        self.parent = User.objects.create_user(
            email="message.parent@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
            first_name="Pat",
            last_name="Parent",
            email_verified_at=timezone.now(),
        )
        self.link = ParentLink.objects.create(
            student=self.minor,
            parent=self.parent,
            status=ParentLink.Status.APPROVED,
            decided_at=timezone.now(),
        )
        self.staff = User.objects.create_superuser(
            email="message.staff@example.com",
            password="Valid-password-123",
        )
        self.subject = Subject.objects.create(name="Messaging mathematics")

        self.identity_badge = self.approve_badge("IDENTITY")
        self.dbs_badge = self.approve_badge("ENHANCED_DBS")

    def create_student(self, email, dob):
        student = User.objects.create_user(
            email=email,
            role=User.Role.STUDENT,
            password="Valid-password-123",
            first_name="Casey",
            last_name="Learner",
            email_verified_at=timezone.now(),
        )
        student.student_profile.date_of_birth = dob
        student.student_profile.save(update_fields=("date_of_birth",))
        return student

    def approve_badge(self, code):
        return TutorBadge.objects.create(
            tutor=self.tutor,
            badge_type=BadgeType.objects.get(code=code),
            status=TutorBadge.Status.APPROVED,
            reviewed_at=timezone.now(),
            expires_on=timezone.localdate() + timedelta(days=30),
        )

    def create_lesson(self, student, status=Lesson.Status.CONFIRMED):
        return Lesson.objects.create(
            tutor=self.tutor,
            student=student,
            booked_by=student,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=timezone.now() + timedelta(days=2),
            duration_minutes=60,
            price_per_hour=Decimal("40.00"),
            amount=Decimal("40.00"),
            status=status,
        )

    def create_conversation(self, student=None, actor=None):
        student = student or self.student
        return get_or_create_conversation(
            tutor=self.tutor,
            student=student,
            actor=actor or student,
        )

    def send(self, conversation, sender, body="Hello there."):
        return send_message(
            conversation_id=conversation.pk,
            sender=sender,
            body=body,
        )

    def test_conversation_page_has_clear_participants_thread_and_composer(self):
        conversation = self.create_conversation()
        conversation_url = reverse(
            "community:conversation",
            args=(conversation.pk,),
        )

        self.client.force_login(self.student)
        response = self.client.get(conversation_url)
        self.assertContains(
            response,
            f"Messages with {self.tutor_user.public_name}",
        )
        self.assertContains(response, "No messages yet")
        self.assertContains(response, "Send message")
        self.assertContains(response, 'aria-describedby="id_body_help"')

        self.send(conversation, self.student, "A message in the thread.")
        response = self.client.get(conversation_url)
        self.assertContains(response, "A message in the thread.")
        self.assertContains(response, "You")
        self.assertContains(response, 'class="conversation-message is-own"')
        self.assertNotContains(response, "Report this message")

        self.client.force_login(self.tutor_user)
        response = self.client.get(conversation_url)
        self.assertContains(
            response,
            f"Conversation with {self.student.public_name}",
        )
        self.assertContains(response, 'class="conversation-message is-other"')
        self.assertContains(response, "Report this message")

    def test_student_and_tutor_can_message_and_notification_omits_text(self):
        url = reverse(
            "community:start_tutor_conversation",
            args=(self.tutor.public_id,),
        )
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(url).status_code, 200)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, {"body": "A private first message."})
        self.assertEqual(response.status_code, 302)
        conversation = Conversation.objects.get(
            tutor=self.tutor,
            student=self.student,
        )
        self.assertEqual(conversation.messages.count(), 1)
        self.assertEqual(Notification.objects.count(), 1)
        self.assertEqual(
            Notification.objects.get().recipient,
            self.tutor_user,
        )
        self.assertEqual(
            Notification.objects.get().type,
            Notification.Type.NEW_MESSAGE,
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn("A private first message.", mail.outbox[0].body)

        self.client.force_login(self.tutor_user)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("community:conversation", args=(conversation.pk,)),
                {"body": "A safe reply."},
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(conversation.messages.count(), 2)
        self.assertEqual(Notification.objects.count(), 2)
        self.assertEqual(len(mail.outbox), 2)
        self.assertNotIn("A safe reply.", mail.outbox[1].body)

    def test_minor_messages_are_visible_to_current_parent_and_parent_is_labelled(self):
        conversation = self.create_conversation(self.minor)
        self.client.force_login(self.minor)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("community:conversation", args=(conversation.pk,)),
                {"body": "I need help with homework."},
            )
        self.assertEqual(response.status_code, 302)
        self.assertCountEqual(
            Notification.objects.values_list("recipient_id", flat=True),
            (self.tutor_user.pk, self.parent.pk),
        )
        response = self.client.get(
            reverse("community:conversation", args=(conversation.pk,)),
        )
        self.assertNotContains(response, self.minor.email)

        self.client.force_login(self.parent)
        response = self.client.get(
            reverse("community:conversation", args=(conversation.pk,)),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "visible to the student's currently approved parent")
        self.assertContains(response, "I need help with homework.")

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("community:conversation", args=(conversation.pk,)),
                {"body": "I am the parent."},
            )
        self.assertEqual(response.status_code, 302)
        response = self.client.get(
            reverse("community:conversation", args=(conversation.pk,)),
        )
        self.assertContains(response, "(Parent)")
        self.assertNotContains(response, self.parent.email)

    def test_unlinked_minor_and_lapsed_parent_cannot_open_conversation(self):
        conversation = self.create_conversation(self.minor)
        self.client.force_login(self.minor)
        self.assertEqual(
            self.client.get(
                reverse("community:conversation", args=(conversation.pk,)),
            ).status_code,
            200,
        )

        self.link.status = ParentLink.Status.ENDED
        self.link.ended_at = timezone.now()
        self.link.save(update_fields=("status", "ended_at", "updated_at"))
        self.client.force_login(self.parent)
        self.assertEqual(
            self.client.get(
                reverse("community:conversation", args=(conversation.pk,)),
            ).status_code,
            404,
        )
        unlinked_minor = self.create_student(
            "message.unlinked@example.com",
            timezone.localdate() - timedelta(days=14 * 365),
        )
        unlinked_conversation = Conversation.objects.create(
            tutor=self.tutor,
            student=unlinked_minor,
        )
        self.client.force_login(unlinked_minor)
        self.assertEqual(
            self.client.get(
                reverse(
                    "community:conversation",
                    args=(unlinked_conversation.pk,),
                ),
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                reverse(
                    "community:start_tutor_conversation",
                    args=(self.tutor.public_id,),
                ),
            ).status_code,
            404,
        )
        self.client.force_login(self.minor)
        self.assertEqual(
            self.client.get(
                reverse("community:conversation", args=(conversation.pk,)),
            ).status_code,
            404,
        )

    def test_inbox_is_scoped_to_participants_and_current_parent_access(self):
        adult_conversation = self.create_conversation()
        self.send(adult_conversation, self.student, "Adult thread.")
        stranger = self.create_student(
            "message.stranger@example.com",
            timezone.localdate() - timedelta(days=19 * 365),
        )
        self.client.force_login(stranger)
        response = self.client.get(reverse("community:messages"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No conversations yet")
        self.assertContains(response, "Find a tutor to message")
        self.assertNotContains(response, "Adult thread.")
        self.assertEqual(
            self.client.get(
                reverse(
                    "community:conversation",
                    args=(adult_conversation.pk,),
                ),
            ).status_code,
            404,
        )

        self.client.force_login(self.student)
        response = self.client.get(reverse("community:messages"))
        self.assertContains(response, "Taylor T.")
        self.assertContains(response, "Adult thread.")
        self.assertContains(response, 'class="conversation-list-item"')
        self.assertContains(response, "Last activity")
        self.assertEqual(
            self.client.get(
                reverse(
                    "community:conversation",
                    args=(adult_conversation.pk,),
                ),
            ).status_code,
            200,
        )

        minor_conversation = self.create_conversation(self.minor)
        self.send(minor_conversation, self.minor, "Minor thread.")
        self.client.force_login(self.parent)
        response = self.client.get(reverse("community:messages"))
        self.assertContains(response, "Minor thread.")
        self.assertContains(response, f"Tutor: {self.tutor_user.public_name}")
        self.assertContains(response, f"Student: {self.minor.public_name}")
        self.assertContains(response, "Open conversation with")
        self.assertContains(
            response,
            "An approved parent may also view these messages.",
        )
        self.link.status = ParentLink.Status.ENDED
        self.link.ended_at = timezone.now()
        self.link.save(update_fields=("status", "ended_at", "updated_at"))
        response = self.client.get(reverse("community:messages"))
        self.assertNotContains(response, "Minor thread.")

    def test_parent_access_ends_at_18_unless_student_keeps_it(self):
        conversation = self.create_conversation(self.minor)
        self.minor.student_profile.date_of_birth = date(2007, 6, 2)
        self.minor.student_profile.save(update_fields=("date_of_birth",))
        self.client.force_login(self.parent)
        url = reverse("community:conversation", args=(conversation.pk,))

        with (
            patch("accounts.models.timezone.localdate", return_value=date(2025, 6, 1)),
            patch("accounts.services.timezone.localdate", return_value=date(2025, 6, 1)),
        ):
            self.assertEqual(self.client.get(url).status_code, 200)
            self.assertEqual(
                self.client.get(
                    reverse(
                        "community:start_tutor_conversation",
                        args=(self.tutor.public_id,),
                    ),
                ).status_code,
                200,
            )

        with (
            patch("accounts.models.timezone.localdate", return_value=date(2025, 6, 2)),
            patch("accounts.services.timezone.localdate", return_value=date(2025, 6, 2)),
        ):
            self.assertEqual(self.client.get(url).status_code, 404)
            self.link.adult_consent_at = timezone.now()
            self.link.save(update_fields=("adult_consent_at", "updated_at"))
            self.assertEqual(self.client.get(url).status_code, 200)

    def test_tutor_needs_valid_checks_for_minor_messages_and_cannot_start_without_shared_lesson(self):
        conversation = self.create_conversation(self.minor)
        with self.captureOnCommitCallbacks(execute=True):
            self.send(conversation, self.minor)

        self.dbs_badge.status = TutorBadge.Status.REJECTED
        self.dbs_badge.save(update_fields=("status", "updated_at"))
        with self.assertRaises(MessagingError):
            self.send(conversation, self.tutor_user, "Tutor reply.")
        self.assertEqual(conversation.messages.count(), 1)

        self.client.force_login(self.tutor_user)
        start_url = reverse(
            "community:start_student_conversation",
            args=(self.student.pk,),
        )
        self.assertEqual(self.client.get(start_url).status_code, 404)
        self.create_lesson(self.student)
        self.assertEqual(self.client.get(start_url).status_code, 200)

    def test_contact_details_are_rejected_and_sender_rate_limit_is_shared(self):
        conversation = self.create_conversation()
        for content in (
            "Email me at learner@example.com",
            "Call 07700 900123",
            "See https://example.com",
        ):
            with self.subTest(content=content):
                with self.assertRaises(MessagingError):
                    self.send(conversation, self.student, content)
        self.assertEqual(conversation.messages.count(), 0)

        with patch("community.services.MESSAGE_LIMIT_PER_HOUR", 1):
            self.send(conversation, self.student, "First message.")
            with self.assertRaises(MessagingError):
                self.send(conversation, self.student, "Second message.")
        self.assertEqual(conversation.messages.count(), 1)

    def test_messages_can_be_reported_and_staff_access_is_audited(self):
        conversation = self.create_conversation()
        message = self.send(conversation, self.student, "Please review this.")
        report_url = reverse("community:report_message", args=(message.pk,))
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(report_url).status_code, 200)
        response = self.client.post(
            report_url,
            {
                "category": Report.Category.CONDUCT,
                "details": "This message is concerning.",
            },
        )
        self.assertEqual(response.status_code, 200)
        report = Report.objects.get(target_object_id=message.pk)

        self.client.force_login(self.staff)
        self.assertEqual(
            self.client.get(
                reverse("community:conversation", args=(conversation.pk,)),
            ).status_code,
            404,
        )
        staff_url = reverse(
            "community:reported_conversation",
            args=(report.pk,),
        )
        self.assertEqual(self.client.get(staff_url).status_code, 200)
        self.assertEqual(
            StaffConversationAccessAudit.objects.filter(
                actor=self.staff,
                report=report,
                conversation=conversation,
            ).count(),
            1,
        )
        self.assertEqual(self.client.get(staff_url).status_code, 200)
        self.assertEqual(
            StaffConversationAccessAudit.objects.filter(report=report).count(),
            2,
        )

    def test_export_includes_messages_and_deletion_anonymizes_sender(self):
        conversation = self.create_conversation()
        message = self.send(conversation, self.student, "My own message.")
        export = _user_export(self.student)
        self.assertEqual(export["conversations"][0]["messages"][0]["body"], message.body)
        self.assertTrue(
            export["conversations"][0]["messages"][0]["sent_by_user"]
        )

        _anonymize_user(self.student)
        message.refresh_from_db()
        self.assertIsNone(message.sender)
        self.assertEqual(message.body, "")
        self.assertTrue(message.removed)

    def test_messages_are_escaped_in_the_thread(self):
        conversation = self.create_conversation()
        self.send(conversation, self.student, "<script>alert(1)</script>")
        self.client.force_login(self.tutor_user)
        response = self.client.get(
            reverse("community:conversation", args=(conversation.pk,)),
        )
        self.assertContains(response, "&lt;script&gt;alert(1)&lt;/script&gt;")
        self.assertNotContains(response, "<script>alert(1)</script>")

    def test_suspension_blocks_messaging(self):
        conversation = self.create_conversation()
        self.tutor_user.is_active = False
        self.tutor_user.is_suspended = True
        self.tutor_user.save(update_fields=("is_active", "is_suspended", "updated_at"))
        with self.assertRaises(MessagingError):
            self.send(conversation, self.student)

        self.client.force_login(self.tutor_user)
        self.assertEqual(
            self.client.get(
                reverse("community:conversation", args=(conversation.pk,)),
            ).status_code,
            302,
        )

