from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core import mail
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import ParentLink
from bookings.models import Lesson, RescheduleRequest
from bookings.services import SYSTEM_CANCELLATION_REASON
from tutors.models import (
    Favourite,
    Subject,
    SubjectOffered,
    TeachingLevel,
    TutorProfile,
)

from .models import (
    CommunityComment,
    ContactEnquiry,
    ModerationAuditEntry,
    Reaction,
    Report,
    Review,
    SubmissionRateLimit,
    TutorQuestion,
)
from notifications.models import Notification
from .services import (
    CONTACT_LIMIT_PER_HOUR,
    QUESTION_LIMIT_PER_HOUR,
    ModerationActionError,
    ReportSubmissionError,
    ReviewActionError,
    TutorQuestionError,
    answer_tutor_question,
    consume_submission_rate_limit,
    create_comment,
    create_review,
    create_tutor_question,
    delete_comment,
    delete_review,
    edit_review,
    hide_tutor_profile,
    may_review_tutor,
    restore_account,
    staff_report_queryset,
    submit_report,
    suspend_account,
    toggle_reaction,
)

User = get_user_model()


class CommunityFixtureMixin:
    def setUp(self):
        self.staff = User.objects.create_superuser(
            email="community.staff@example.com",
            password="Valid-password-123",
        )
        self.reporter = User.objects.create_user(
            email="community.reporter@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
            first_name="Minor",
            last_name="Reporter",
        )
        self.reporter.student_profile.date_of_birth = (
            timezone.localdate() - timedelta(days=16 * 365)
        )
        self.reporter.student_profile.save(update_fields=("date_of_birth",))
        self.tutor_user = User.objects.create_user(
            email="community.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            first_name="Community",
            last_name="Tutor",
            email_verified_at=timezone.now(),
        )
        self.tutor = self.tutor_user.tutor_profile
        self.tutor.is_published = True
        self.tutor.save(update_fields=("is_published",))
        self.subject = Subject.objects.get(name="Mathematics")
        SubjectOffered.objects.create(
            tutor=self.tutor,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            price_per_hour=Decimal("35.00"),
        )

    def create_lesson(self, *, booked_by=None, student=None, status=Lesson.Status.REQUESTED, days_ahead=3):
        student = student or self.reporter
        return Lesson.objects.create(
            tutor=self.tutor,
            student=student,
            booked_by=booked_by or student,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=timezone.now() + timedelta(days=days_ahead),
            duration_minutes=60,
            price_per_hour=Decimal("35.00"),
            amount=Decimal("35.00"),
            status=status,
        )

    def create_student(self, email, dob):
        student = User.objects.create_user(
            email=email,
            role=User.Role.STUDENT,
            password="Valid-password-123",
            first_name="Casey",
        )
        student.student_profile.date_of_birth = dob
        student.student_profile.save(update_fields=("date_of_birth",))
        return student


class ContactEnquiryTests(CommunityFixtureMixin, TestCase):
    def test_public_form_saves_enquiry_and_emails_staff(self):
        url = reverse("community:contact")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="contact-page"')
        self.assertContains(response, "Send an enquiry")
        self.assertContains(response, "Before you send")
        self.assertContains(response, "not for emergencies or safeguarding reports")
        self.assertContains(response, "call 999")
        self.assertContains(response, 'name="website"')
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                url,
                {
                    "name": "Alex Example",
                    "email": "Alex@example.com",
                    "subject": "A question",
                    "message": "Please contact me about tutoring.",
                    "website": "",
                },
                REMOTE_ADDR="192.0.2.10",
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Your enquiry has been received.")
        enquiry = ContactEnquiry.objects.get()
        self.assertEqual(enquiry.name, "Alex Example")
        self.assertEqual(enquiry.email, "alex@example.com")
        self.assertEqual(enquiry.message, "Please contact me about tutoring.")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.staff.email])
        self.assertIn("/notifications/", mail.outbox[0].body)
        self.assertNotIn(enquiry.message, mail.outbox[0].body)
        self.assertTrue(
            Notification.objects.filter(
                recipient=self.staff,
                type=Notification.Type.CONTACT_ENQUIRY,
            ).exists()
        )

    def test_honeypot_discards_submission_without_storing_or_emailing(self):
        response = self.client.post(
            reverse("community:contact"),
            {
                "name": "Spam Bot",
                "email": "spam@example.com",
                "subject": "Spam",
                "message": "Spam message.",
                "website": "https://spam.example.com",
            },
            REMOTE_ADDR="192.0.2.11",
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Thank you for contacting us")
        self.assertFalse(ContactEnquiry.objects.exists())
        self.assertEqual(mail.outbox, [])

    def test_rate_limit_is_shared_by_clients_for_the_same_ip(self):
        url = reverse("community:contact")
        payload = {
            "name": "Alex Example",
            "email": "alex@example.com",
            "subject": "A question",
            "message": "Please contact me.",
            "website": "",
        }
        with self.captureOnCommitCallbacks(execute=True):
            for _ in range(CONTACT_LIMIT_PER_HOUR):
                response = self.client.post(
                    url,
                    payload,
                    REMOTE_ADDR="192.0.2.12",
                )
                self.assertEqual(response.status_code, 200)

            other_client = self.client_class()
            limited = other_client.post(
                url,
                payload,
                REMOTE_ADDR="192.0.2.12",
            )
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(ContactEnquiry.objects.count(), CONTACT_LIMIT_PER_HOUR)
        self.assertEqual(len(mail.outbox), CONTACT_LIMIT_PER_HOUR)
        self.assertTrue(
            consume_submission_rate_limit(
                scope="contact_ip",
                key="192.0.2.13",
                limit=CONTACT_LIMIT_PER_HOUR,
            )
        )
        self.assertEqual(SubmissionRateLimit.objects.count(), 2)

    def test_header_injection_is_rejected(self):
        response = self.client.post(
            reverse("community:contact"),
            {
                "name": "Alex Example",
                "email": "alex@example.com\r\nBcc: victim@example.com",
                "subject": "A question\r\nBcc: victim@example.com",
                "message": "Please contact me.",
                "website": "",
            },
            REMOTE_ADDR="192.0.2.14",
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(ContactEnquiry.objects.exists())
        self.assertEqual(mail.outbox, [])

    def test_staff_can_view_and_mark_enquiries_handled_in_admin(self):
        enquiry = ContactEnquiry.objects.create(
            name="Alex Example",
            email="alex@example.com",
            subject="A question",
            message="Please contact me.",
        )
        self.client.force_login(self.staff)
        url = reverse("admin:community_contactenquiry_change", args=(enquiry.pk,))
        self.assertEqual(self.client.get(url).status_code, 200)
        response = self.client.post(
            url,
            {
                "name": enquiry.name,
                "email": enquiry.email,
                "subject": enquiry.subject,
                "message": enquiry.message,
                "handled": "on",
                "_save": "Save",
            },
        )
        self.assertEqual(response.status_code, 302)
        enquiry.refresh_from_db()
        self.assertTrue(enquiry.handled)
        self.assertEqual(enquiry.handled_by, self.staff)
        self.assertIsNotNone(enquiry.handled_at)

    def test_contact_admin_requires_dedicated_permission(self):
        staff_user = User.objects.create_user(
            email="community.contact.staff@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            is_staff=True,
        )
        enquiry = ContactEnquiry.objects.create(
            name="Alex Example",
            email="alex@example.com",
            subject="A question",
            message="Please contact me.",
        )
        self.client.force_login(staff_user)
        url = reverse("admin:community_contactenquiry_change", args=(enquiry.pk,))
        self.assertEqual(self.client.get(url).status_code, 403)


class TutorQuestionTests(CommunityFixtureMixin, TestCase):
    def create_adult_student(self, email="community.adult.questioner@example.com"):
        user = User.objects.create_user(
            email=email,
            role=User.Role.STUDENT,
            password="Valid-password-123",
            first_name="Taylor",
            last_name="Questioner",
            email_verified_at=timezone.now(),
        )
        user.student_profile.date_of_birth = (
            timezone.localdate() - timedelta(days=21 * 365)
        )
        user.student_profile.save(update_fields=("date_of_birth",))
        return user

    def create_question(self, asker=None):
        return create_tutor_question(
            tutor_id=self.tutor.pk,
            asker=asker or self.create_adult_student(),
            subject=self.subject,
            question="How do you help with revision?",
        )

    def page_url(self):
        return reverse("community:tutor_questions", args=(self.tutor.public_id,))

    def test_question_page_uses_community_layout_and_role_specific_actions(self):
        response = self.client.get(self.page_url())
        self.assertContains(response, "Tutor community")
        self.assertContains(response, "Back to tutor profile")
        self.assertContains(response, "Log in to ask a question")

        asker = self.create_adult_student()
        question = self.create_question(asker)
        answer_tutor_question(
            question_id=question.pk,
            tutor_user=self.tutor_user,
            answer="We practise with clear examples.",
        )
        self.client.force_login(asker)
        response = self.client.get(self.page_url())
        self.assertContains(response, "Ask a question")
        self.assertContains(response, 'name="action" value="ask"')
        self.assertContains(response, 'class="surface-panel tutor-question-card"')
        self.assertContains(response, "We practise with clear examples.")

    def test_question_submission_requires_interaction_and_excludes_unlinked_minor(self):
        self.reporter.email_verified_at = timezone.now()
        self.reporter.save(update_fields=("email_verified_at",))
        self.client.force_login(self.reporter)
        response = self.client.post(
            self.page_url(),
            {
                "action": "ask",
                "subject": self.subject.pk,
                "question": "How do you teach algebra?",
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(TutorQuestion.objects.exists())

        adult = self.create_adult_student()
        self.client.force_login(adult)
        response = self.client.post(
            self.page_url(),
            {
                "action": "ask",
                "subject": self.subject.pk,
                "question": "How do you teach algebra?",
            },
        )
        self.assertEqual(response.status_code, 302)
        question = TutorQuestion.objects.get()
        self.assertEqual(question.asker, adult)
        self.assertEqual(question.tutor, self.tutor)

    def test_tutor_cannot_ask_on_own_profile(self):
        with self.assertRaises(TutorQuestionError):
            create_tutor_question(
                tutor_id=self.tutor.pk,
                asker=self.tutor_user,
                subject=self.subject,
                question="Can I ask myself?",
            )
        self.assertFalse(TutorQuestion.objects.exists())

    def test_suspended_users_cannot_ask_or_answer(self):
        asker = self.create_adult_student()
        asker.is_active = False
        asker.is_suspended = True
        asker.save(update_fields=("is_active", "is_suspended", "updated_at"))
        with self.assertRaises(TutorQuestionError):
            create_tutor_question(
                tutor_id=self.tutor.pk,
                asker=asker,
                subject=self.subject,
                question="Can I still ask?",
            )

        question = self.create_question(
            self.create_adult_student("community.other.adult.questioner@example.com")
        )
        self.tutor_user.is_active = False
        self.tutor_user.is_suspended = True
        self.tutor_user.save(
            update_fields=("is_active", "is_suspended", "updated_at")
        )
        with self.assertRaises(TutorQuestionError):
            answer_tutor_question(
                question_id=question.pk,
                tutor_user=self.tutor_user,
                answer="I cannot answer while suspended.",
            )

    def test_only_profile_tutor_can_answer_or_edit(self):
        asker = self.create_adult_student()
        question = self.create_question(asker)
        another_tutor = User.objects.create_user(
            email="community.other.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        with self.assertRaises(TutorQuestionError):
            answer_tutor_question(
                question_id=question.pk,
                tutor_user=another_tutor,
                answer="An answer.",
            )
        with self.assertRaises(TutorQuestionError):
            answer_tutor_question(
                question_id=question.pk,
                tutor_user=asker,
                answer="An answer.",
            )

        answered = answer_tutor_question(
            question_id=question.pk,
            tutor_user=self.tutor_user,
            answer="I use worked examples.",
        )
        answered_at = answered.answered_at
        edited = answer_tutor_question(
            question_id=question.pk,
            tutor_user=self.tutor_user,
            answer="I use worked examples and practice questions.",
        )
        self.assertEqual(edited.answer, "I use worked examples and practice questions.")
        self.assertEqual(edited.answered_at, answered_at)

    def test_contact_details_and_links_are_rejected_in_questions_and_answers(self):
        asker = self.create_adult_student()
        for content in (
            "Email me at learner@example.com",
            "Call 07700 900123",
            "Visit https://example.com",
        ):
            with self.subTest(content=content):
                with self.assertRaises(TutorQuestionError):
                    create_tutor_question(
                        tutor_id=self.tutor.pk,
                        asker=asker,
                        subject=self.subject,
                        question=content,
                    )

        question = self.create_question(asker)
        for content in (
            "Email me at tutor@example.com",
            "Call 07700 900123",
            "Visit example.com",
        ):
            with self.subTest(content=content):
                with self.assertRaises(TutorQuestionError):
                    answer_tutor_question(
                        question_id=question.pk,
                        tutor_user=self.tutor_user,
                        answer=content,
                    )
        self.assertFalse(question.answer)

    def test_question_rate_limit_is_shared_by_the_database_counter(self):
        asker = self.create_adult_student()
        for index in range(QUESTION_LIMIT_PER_HOUR):
            create_tutor_question(
                tutor_id=self.tutor.pk,
                asker=asker,
                subject=self.subject,
                question=f"Question number {index}.",
            )
        with self.assertRaises(TutorQuestionError):
            create_tutor_question(
                tutor_id=self.tutor.pk,
                asker=asker,
                subject=self.subject,
                question="One question too many.",
            )
        self.assertEqual(TutorQuestion.objects.count(), QUESTION_LIMIT_PER_HOUR)

    def test_visibility_unanswered_private_answered_public_and_hidden_private(self):
        asker = self.create_adult_student()
        question = self.create_question(asker)
        self.client.logout()
        response = self.client.get(self.page_url())
        self.assertNotContains(response, question.question)

        self.client.force_login(asker)
        self.assertContains(self.client.get(self.page_url()), question.question)
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(self.page_url()), question.question)
        answer_tutor_question(
            question_id=question.pk,
            tutor_user=self.tutor_user,
            answer="Practice makes progress.",
        )
        self.client.logout()
        self.assertContains(self.client.get(self.page_url()), question.question)
        self.assertContains(self.client.get(self.page_url()), "Practice makes progress.")

        question.hidden = True
        question.save(update_fields=("hidden", "updated_at"))
        self.assertNotContains(self.client.get(self.page_url()), question.question)
        self.client.force_login(asker)
        self.assertContains(self.client.get(self.page_url()), question.question)
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(self.page_url()), "Hidden by staff")

    def test_question_uses_minor_public_name_and_never_shows_picture(self):
        child = self.create_student(
            "community.public.minor@example.com",
            timezone.localdate() - timedelta(days=12 * 365),
        )
        child.email_verified_at = timezone.now()
        child.save(update_fields=("email_verified_at", "updated_at"))
        parent = User.objects.create_user(
            email="community.public.parent@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        ParentLink.objects.create(
            student=child,
            parent=parent,
            status=ParentLink.Status.APPROVED,
            decided_at=timezone.now(),
            consent_given_at=timezone.now(),
            consent_given_by=parent,
        )
        question = self.create_question(child)
        answer_tutor_question(
            question_id=question.pk,
            tutor_user=self.tutor_user,
            answer="We work through examples together.",
        )
        comment = CommunityComment.objects.create(
            question=question,
            author=child,
            body="This helped me understand fractions.",
        )
        child.picture.name = "private/minor.png"
        child.save(update_fields=("picture",))
        response = self.client.get(self.page_url())
        self.assertContains(response, "Casey")
        self.assertNotContains(response, "Child")
        self.assertNotContains(response, child.email)
        self.assertNotContains(response, "profile_picture")
        self.assertContains(response, comment.body)

    def test_questions_can_be_reported_and_staff_can_hide_in_admin(self):
        asker = self.create_adult_student()
        question = self.create_question(asker)
        answer_tutor_question(
            question_id=question.pk,
            tutor_user=self.tutor_user,
            answer="I use examples.",
        )
        question.refresh_from_db()
        self.client.force_login(
            self.create_adult_student("community.question.reporter@example.com")
        )
        response = self.client.post(
            reverse("community:report_question", args=(question.pk,)),
            {
                "category": Report.Category.OTHER,
                "details": "This answer needs review.",
            },
        )
        self.assertEqual(response.status_code, 200)
        report = Report.objects.get()
        self.assertEqual(report.target, question)

        self.client.force_login(self.staff)
        admin_url = reverse("admin:community_tutorquestion_change", args=(question.pk,))
        response = self.client.post(
            admin_url,
            {
                "tutor": question.tutor_id,
                "asker": question.asker_id,
                "subject": question.subject_id,
                "question": question.question,
                "answer": question.answer,
                "answered_at_0": question.answered_at.strftime("%Y-%m-%d"),
                "answered_at_1": question.answered_at.strftime("%H:%M:%S"),
                "created_at_0": question.created_at.strftime("%Y-%m-%d"),
                "created_at_1": question.created_at.strftime("%H:%M:%S"),
                "updated_at_0": question.updated_at.strftime("%Y-%m-%d"),
                "updated_at_1": question.updated_at.strftime("%H:%M:%S"),
                "hidden": "on",
                "_save": "Save",
            },
        )
        self.assertEqual(response.status_code, 302)
        question.refresh_from_db()
        self.assertTrue(question.hidden)


class CommunityContentTests(CommunityFixtureMixin, TestCase):
    def create_adult(self, email):
        user = User.objects.create_user(
            email=email,
            role=User.Role.STUDENT,
            password="Valid-password-123",
            first_name="Adult",
            last_name="Member",
            email_verified_at=timezone.now(),
        )
        user.student_profile.date_of_birth = (
            timezone.localdate() - timedelta(days=24 * 365)
        )
        user.student_profile.save(update_fields=("date_of_birth",))
        return user

    def create_answered_question(self, asker=None):
        asker = asker or self.create_adult("community.comment.asker@example.com")
        question = create_tutor_question(
            tutor_id=self.tutor.pk,
            asker=asker,
            subject=self.subject,
            question="How do you teach fractions?",
        )
        answer_tutor_question(
            question_id=question.pk,
            tutor_user=self.tutor_user,
            answer="We use practical examples.",
        )
        question.refresh_from_db()
        return question

    def test_comments_require_answered_questions_and_replies_are_one_level(self):
        author = self.create_adult("community.comment.author@example.com")
        question = self.create_answered_question()
        root = create_comment(
            question_id=question.pk,
            author=author,
            body="This was helpful.",
        )
        reply_author = self.create_adult("community.comment.reply@example.com")
        reply = create_comment(
            question_id=question.pk,
            author=reply_author,
            parent_id=root.pk,
            body="I agree.",
        )
        with self.assertRaises(TutorQuestionError):
            create_comment(
                question_id=question.pk,
                author=author,
                parent_id=reply.pk,
                body="A reply to a reply.",
            )

        other_question = self.create_answered_question(
            self.create_adult("community.comment.other.asker@example.com")
        )
        with self.assertRaises(TutorQuestionError):
            create_comment(
                question_id=other_question.pk,
                author=author,
                parent_id=root.pk,
                body="Wrong thread.",
            )

        unanswered = create_tutor_question(
            tutor_id=self.tutor.pk,
            asker=author,
            subject=self.subject,
            question="A question without an answer.",
        )
        with self.assertRaises(TutorQuestionError):
            create_comment(
                question_id=unanswered.pk,
                author=author,
                body="Cannot comment yet.",
            )

        invalid_reply = CommunityComment(
            question=question,
            author=author,
            parent=reply,
            body="Too deep.",
        )
        with self.assertRaises(ValidationError):
            invalid_reply.full_clean()

    def test_unlinked_minors_and_suspended_users_cannot_post_comments(self):
        question = self.create_answered_question()
        self.reporter.email_verified_at = timezone.now()
        self.reporter.save(update_fields=("email_verified_at",))
        with self.assertRaises(TutorQuestionError):
            create_comment(
                question_id=question.pk,
                author=self.reporter,
                body="An unlinked minor comment.",
            )

        suspended = self.create_adult("community.comment.suspended@example.com")
        suspended.is_active = False
        suspended.is_suspended = True
        suspended.save(update_fields=("is_active", "is_suspended", "updated_at"))
        with self.assertRaises(TutorQuestionError):
            create_comment(
                question_id=question.pk,
                author=suspended,
                body="A suspended comment.",
            )

    def test_author_deletion_keeps_placeholder_when_replies_exist_and_safe_redirects(self):
        author = self.create_adult("community.comment.delete@example.com")
        reply_author = self.create_adult("community.comment.delete.reply@example.com")
        question = self.create_answered_question()
        parent = create_comment(
            question_id=question.pk,
            author=author,
            body="Remove this parent comment.",
        )
        reply = create_comment(
            question_id=question.pk,
            author=reply_author,
            parent_id=parent.pk,
            body="Keep this reply.",
        )
        delete_url = reverse("community:delete_comment", args=(parent.pk,))
        self.client.force_login(author)
        self.assertEqual(self.client.get(delete_url).status_code, 405)
        response = self.client.post(
            delete_url,
            {"next": "https://attacker.example/"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"],
            reverse("community:tutor_questions", args=(self.tutor.public_id,)),
        )
        parent.refresh_from_db()
        self.assertTrue(parent.deleted)
        self.assertEqual(parent.body, "")
        self.assertIsNone(parent.author_id)
        self.assertTrue(CommunityComment.objects.filter(pk=reply.pk).exists())

        standalone = create_comment(
            question_id=question.pk,
            author=author,
            body="Remove this comment.",
        )
        response = self.client.post(
            reverse("community:delete_comment", args=(standalone.pk,)),
            {"next": reverse("community:contact")},
        )
        self.assertEqual(response["Location"], reverse("community:contact"))
        self.assertFalse(CommunityComment.objects.filter(pk=standalone.pk).exists())

    def test_reactions_toggle_switch_remove_and_are_unique(self):
        user = self.create_adult("community.reaction.user@example.com")
        question = self.create_answered_question()
        url = reverse(
            "community:toggle_reaction",
            args=("question", question.pk),
        )
        self.client.force_login(user)
        response = self.client.post(
            url,
            {"reaction": Reaction.Kind.LIKE, "next": "https://evil.example"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"],
            reverse("community:tutor_questions", args=(self.tutor.public_id,)),
        )
        reaction = Reaction.objects.get(user=user)
        self.assertEqual(reaction.reaction, Reaction.Kind.LIKE)

        self.client.post(url, {"reaction": Reaction.Kind.LIKE})
        self.assertFalse(Reaction.objects.filter(user=user).exists())
        self.client.post(url, {"reaction": Reaction.Kind.LIKE})
        self.client.post(url, {"reaction": Reaction.Kind.DISLIKE})
        self.assertEqual(Reaction.objects.filter(user=user).count(), 1)
        self.assertEqual(
            Reaction.objects.get(user=user).reaction,
            Reaction.Kind.DISLIKE,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Reaction.objects.create(
                    user=user,
                    target=question,
                    reaction=Reaction.Kind.LIKE,
                )
        self.client.post(url, {"reaction": Reaction.Kind.DISLIKE})
        self.assertFalse(Reaction.objects.filter(user=user).exists())

        comment = create_comment(
            question_id=question.pk,
            author=user,
            body="A comment to react to.",
        )
        self.client.post(
            reverse("community:toggle_reaction", args=("comment", comment.pk)),
            {"reaction": Reaction.Kind.LIKE},
        )
        reaction = Reaction.objects.get(user=user)
        self.assertEqual(reaction.target, comment)

    def test_hidden_comments_can_be_reported_and_are_hidden_from_the_public(self):
        asker = self.create_adult("community.comment.hidden.asker@example.com")
        commenter = self.create_adult("community.comment.hidden.author@example.com")
        reporter = self.create_adult("community.comment.hidden.reporter@example.com")
        question = self.create_answered_question(asker)
        comment = create_comment(
            question_id=question.pk,
            author=commenter,
            body="A comment for moderation.",
        )
        self.client.force_login(reporter)
        response = self.client.post(
            reverse("community:report_comment", args=(comment.pk,)),
            {
                "category": Report.Category.OTHER,
                "details": "Please review this comment.",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Report.objects.get().target, comment)

        self.client.force_login(self.staff)
        admin_url = reverse("admin:community_communitycomment_change", args=(comment.pk,))
        response = self.client.post(
            admin_url,
            {
                "question": comment.question_id,
                "author": comment.author_id,
                "parent": "",
                "body": comment.body,
                "deleted": "",
                "hidden": "on",
                "_save": "Save",
            },
        )
        self.assertEqual(response.status_code, 302)
        comment.refresh_from_db()
        self.assertTrue(comment.hidden)

        self.client.logout()
        response = self.client.get(
            reverse("community:tutor_questions", args=(self.tutor.public_id,))
        )
        self.assertNotContains(response, comment.body)
        self.client.force_login(commenter)
        self.assertContains(
            self.client.get(
                reverse("community:tutor_questions", args=(self.tutor.public_id,))
            ),
            "Hidden by staff",
        )
        self.client.force_login(reporter)
        self.assertEqual(
            self.client.get(
                reverse("community:report_comment", args=(comment.pk,))
            ).status_code,
            404,
        )

    def test_comment_and_reaction_queries_do_not_grow_with_comment_count(self):
        asker = self.create_adult("community.comment.query.asker@example.com")
        author = self.create_adult("community.comment.query.author@example.com")
        question = self.create_answered_question(asker)
        first = create_comment(
            question_id=question.pk,
            author=author,
            body="First comment.",
        )
        Reaction.objects.create(
            user=asker,
            target=question,
            reaction=Reaction.Kind.LIKE,
        )
        Reaction.objects.create(
            user=asker,
            target=first,
            reaction=Reaction.Kind.LIKE,
        )
        self.client.force_login(asker)
        page_url = reverse(
            "community:tutor_questions",
            args=(self.tutor.public_id,),
        )
        with CaptureQueriesContext(connection) as one_item:
            self.client.get(page_url)

        for index in range(8):
            comment = create_comment(
                question_id=question.pk,
                author=author,
                body=f"Another comment {index}.",
            )
            Reaction.objects.create(
                user=asker,
                target=comment,
                reaction=Reaction.Kind.DISLIKE,
            )
        with CaptureQueriesContext(connection) as many_items:
            self.client.get(page_url)

        self.assertEqual(len(one_item), len(many_items))


class TutorReviewTests(CommunityFixtureMixin, TestCase):
    def create_adult(self, email):
        user = User.objects.create_user(
            email=email,
            role=User.Role.STUDENT,
            password="Valid-password-123",
            first_name="Review",
            last_name="Writer",
            email_verified_at=timezone.now(),
        )
        user.student_profile.date_of_birth = (
            timezone.localdate() - timedelta(days=24 * 365)
        )
        user.student_profile.save(update_fields=("date_of_birth",))
        return user

    def completed_lesson(self, student):
        return self.create_lesson(
            student=student,
            status=Lesson.Status.COMPLETED,
            days_ahead=-3,
        )

    def review_url(self):
        return reverse("community:submit_review", args=(self.tutor.public_id,))

    def create_answered_question(self, asker=None):
        asker = asker or self.create_adult(
            "community.review.question.asker@example.com",
        )
        question = create_tutor_question(
            tutor_id=self.tutor.pk,
            asker=asker,
            subject=self.subject,
            question="How do you teach fractions?",
        )
        answer_tutor_question(
            question_id=question.pk,
            tutor_user=self.tutor_user,
            answer="We use practical examples.",
        )
        return question

    def test_completed_student_can_review_once_then_edit_and_delete(self):
        student = self.create_adult("community.review.student@example.com")
        self.completed_lesson(student)
        self.client.force_login(student)

        response = self.client.post(
            self.review_url(),
            {"rating": "5", "text": "Clear and patient explanations."},
        )
        self.assertEqual(response.status_code, 302)
        review = Review.objects.get(tutor=self.tutor, reviewer=student)
        self.assertEqual(review.rating, 5)

        self.client.post(
            self.review_url(),
            {"rating": "4", "text": "A duplicate review."},
        )
        self.assertEqual(Review.objects.filter(reviewer=student).count(), 1)
        self.assertEqual(review.rating, 5)

        response = self.client.post(
            reverse("community:edit_review", args=(review.pk,)),
            {"rating": "4", "text": "Updated after another lesson."},
        )
        self.assertEqual(response.status_code, 302)
        review.refresh_from_db()
        self.assertEqual(review.rating, 4)
        self.assertIsNotNone(review.edited_at)
        self.assertEqual(review.text, "Updated after another lesson.")
        self.assertContains(
            self.client.get(
                reverse("tutors:public_profile", args=(self.tutor.public_id,)),
            ),
            "4.0 out of 5",
        )

        response = self.client.post(
            reverse("community:delete_review", args=(review.pk,)),
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Review.objects.filter(pk=review.pk).exists())
        self.assertContains(
            self.client.get(
                reverse("tutors:public_profile", args=(self.tutor.public_id,)),
            ),
            "No reviews yet",
        )

    def test_parent_needs_current_access_to_a_child_with_a_completed_lesson(self):
        child = self.reporter
        child.email_verified_at = timezone.now()
        child.save(update_fields=("email_verified_at",))
        parent = User.objects.create_user(
            email="community.review.parent@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        link = ParentLink.objects.create(
            student=child,
            parent=parent,
            status=ParentLink.Status.APPROVED,
            decided_at=timezone.now(),
        )
        self.completed_lesson(child)
        self.assertTrue(may_review_tutor(parent, self.tutor))
        review = create_review(
            tutor_id=self.tutor.pk,
            reviewer=parent,
            rating=4,
            text="Good progress.",
        )

        link.status = ParentLink.Status.ENDED
        link.ended_at = timezone.now()
        link.save()
        self.assertFalse(may_review_tutor(parent, self.tutor))
        with self.assertRaises(ReviewActionError):
            edit_review(
                review_id=review.pk,
                reviewer=parent,
                rating=5,
                text="Still good.",
            )

    def test_unlinked_minor_and_tutor_themselves_cannot_review(self):
        self.reporter.email_verified_at = timezone.now()
        self.reporter.save(update_fields=("email_verified_at",))
        self.completed_lesson(self.reporter)
        self.assertFalse(may_review_tutor(self.reporter, self.tutor))

        self.client.force_login(self.reporter)
        response = self.client.post(
            self.review_url(),
            {"rating": "5", "text": "A review."},
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Review.objects.exists())

        self.completed_lesson(self.tutor_user)
        self.assertFalse(may_review_tutor(self.tutor_user, self.tutor))

    def test_rating_and_contact_details_are_rejected_and_rating_is_constrained(self):
        student = self.create_adult("community.review.invalid@example.com")
        self.completed_lesson(student)
        with self.assertRaises(ReviewActionError):
            create_review(
                tutor_id=self.tutor.pk,
                reviewer=student,
                rating=6,
                text="Too many stars.",
            )
        with self.assertRaises(ReviewActionError):
            create_review(
                tutor_id=self.tutor.pk,
                reviewer=student,
                rating=4,
                text="Email me at writer@example.com",
            )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Review.objects.create(
                    tutor=self.tutor,
                    reviewer=student,
                    rating=6,
                    text="Invalid rating.",
                )

    def test_public_profile_uses_public_name_and_reports_can_hide_reviews(self):
        reviewer = self.reporter
        reviewer.email_verified_at = timezone.now()
        reviewer.save(update_fields=("email_verified_at",))
        parent = User.objects.create_user(
            email="community.review.child-parent@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        ParentLink.objects.create(
            student=reviewer,
            parent=parent,
            status=ParentLink.Status.APPROVED,
            decided_at=timezone.now(),
        )
        self.completed_lesson(reviewer)
        review = create_review(
            tutor_id=self.tutor.pk,
            reviewer=reviewer,
            rating=5,
            text="The lessons were useful.",
        )
        public_url = reverse("tutors:public_profile", args=(self.tutor.public_id,))
        response = self.client.get(public_url)
        self.assertContains(response, "Minor")
        self.assertContains(response, "The lessons were useful.")
        self.assertContains(response, "5.0 out of 5")
        self.assertNotContains(response, "Reporter")
        self.assertNotContains(response, reviewer.email)
        self.assertNotContains(
            response,
            reverse("accounts:profile_picture", args=(reviewer.pk,)),
        )

        reporter = self.create_adult("community.review.reporter@example.com")
        self.client.force_login(reporter)
        response = self.client.post(
            reverse("community:report_review", args=(review.pk,)),
            {
                "category": Report.Category.OTHER,
                "details": "Please review this content.",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Report.objects.get().target, review)

        self.client.force_login(self.staff)
        response = self.client.post(
            reverse("admin:community_review_change", args=(review.pk,)),
            {
                "tutor": review.tutor_id,
                "reviewer": review.reviewer_id,
                "rating": review.rating,
                "text": review.text,
                "edited_at": "",
                "created_at": review.created_at.strftime("%Y-%m-%d %H:%M:%S"),
                "updated_at": review.updated_at.strftime("%Y-%m-%d %H:%M:%S"),
                "hidden": "on",
                "_save": "Save",
            },
        )
        self.assertEqual(response.status_code, 302)
        review.refresh_from_db()
        self.assertTrue(review.hidden)
        self.client.logout()
        response = self.client.get(public_url)
        self.assertNotContains(response, "The lessons were useful.")
        self.assertContains(response, "No reviews yet")

    def test_reviews_share_comment_threads_and_reactions_without_changing_qa_comments(self):
        reviewer = self.create_adult("community.review.thread.reviewer@example.com")
        self.completed_lesson(reviewer)
        review = create_review(
            tutor_id=self.tutor.pk,
            reviewer=reviewer,
            rating=5,
            text="Very helpful.",
        )
        author = self.create_adult("community.review.thread.author@example.com")
        root = create_comment(
            review_id=review.pk,
            author=author,
            body="I found this useful too.",
        )
        reply = create_comment(
            review_id=review.pk,
            author=reviewer,
            parent_id=root.pk,
            body="Thanks for sharing.",
        )
        with self.assertRaises(TutorQuestionError):
            create_comment(
                review_id=review.pk,
                author=author,
                parent_id=reply.pk,
                body="Replies cannot have replies.",
            )

        second_reviewer = self.create_adult(
            "community.review.thread.second@example.com",
        )
        self.completed_lesson(second_reviewer)
        other_review = create_review(
            tutor_id=self.tutor.pk,
            reviewer=second_reviewer,
            rating=4,
            text="Also helpful.",
        )
        with self.assertRaises(TutorQuestionError):
            create_comment(
                review_id=other_review.pk,
                author=author,
                parent_id=root.pk,
                body="Wrong review thread.",
            )

        question = self.create_answered_question()
        question_comment = create_comment(
            question_id=question.pk,
            author=author,
            body="The answer helped too.",
        )
        self.assertEqual(question_comment.question_id, question.pk)
        self.assertIsNone(question_comment.review_id)
        self.assertEqual(root.review_id, review.pk)
        self.assertIsNone(root.question_id)

        self.client.force_login(author)
        profile_url = reverse("tutors:public_profile", args=(self.tutor.public_id,))
        self.assertContains(self.client.get(profile_url), "I found this useful too.")
        response = self.client.post(
            reverse("community:add_review_comment", args=(review.pk,)),
            {"body": "A comment submitted from the profile."},
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            CommunityComment.objects.filter(
                review=review,
                body="A comment submitted from the profile.",
            ).exists()
        )

        reaction_url = reverse(
            "community:toggle_reaction",
            args=("review", review.pk),
        )
        review_content_type = ContentType.objects.get_for_model(review)
        self.client.post(reaction_url, {"reaction": Reaction.Kind.LIKE})
        self.assertEqual(
            Reaction.objects.get(
                user=author,
                target_content_type=review_content_type,
                target_object_id=review.pk,
            ).reaction,
            "LIKE",
        )
        self.client.post(reaction_url, {"reaction": Reaction.Kind.DISLIKE})
        self.assertEqual(
            Reaction.objects.get(
                user=author,
                target_content_type=review_content_type,
                target_object_id=review.pk,
            ).reaction,
            "DISLIKE",
        )
        self.client.post(reaction_url, {"reaction": Reaction.Kind.DISLIKE})
        self.assertFalse(
            Reaction.objects.filter(
                user=author,
                target_content_type=review_content_type,
                target_object_id=review.pk,
            ).exists()
        )
        comment_reaction_url = reverse(
            "community:toggle_reaction",
            args=("comment", root.pk),
        )
        self.client.post(
            comment_reaction_url,
            {"reaction": Reaction.Kind.LIKE},
        )
        comment_content_type = ContentType.objects.get_for_model(root)
        self.assertTrue(
            Reaction.objects.filter(
                user=author,
                target_content_type=comment_content_type,
                target_object_id=root.pk,
                reaction=Reaction.Kind.LIKE,
            ).exists()
        )

        reporter = self.create_adult("community.review.thread.reporter@example.com")
        self.client.force_login(reporter)
        report_response = self.client.post(
            reverse("community:report_comment", args=(root.pk,)),
            {
                "category": Report.Category.OTHER,
                "details": "Please review this comment.",
            },
        )
        self.assertEqual(report_response.status_code, 200)
        self.assertEqual(Report.objects.get().target, root)

        self.client.force_login(self.staff)
        response = self.client.post(
            reverse("admin:community_communitycomment_change", args=(root.pk,)),
            {
                "question": "",
                "review": review.pk,
                "author": author.pk,
                "parent": "",
                "body": root.body,
                "deleted": "",
                "hidden": "on",
                "_save": "Save",
            },
        )
        self.assertEqual(response.status_code, 302)
        root.refresh_from_db()
        self.assertTrue(root.hidden)
        self.client.logout()
        self.assertNotContains(self.client.get(profile_url), root.body)

    def test_public_profile_query_count_does_not_grow_with_reviews_or_comments(self):
        viewer = self.create_adult("community.review.query.viewer@example.com")

        def add_review(index):
            reviewer = self.create_adult(
                f"community.review.query.reviewer{index}@example.com",
            )
            review = Review.objects.create(
                tutor=self.tutor,
                reviewer=reviewer,
                rating=4,
                text=f"Review {index}.",
            )
            comment = create_comment(
                review_id=review.pk,
                author=viewer,
                body=f"Comment {index}.",
            )
            Reaction.objects.create(
                user=viewer,
                target=review,
                reaction=Reaction.Kind.LIKE,
            )
            Reaction.objects.create(
                user=reviewer,
                target=comment,
                reaction=Reaction.Kind.DISLIKE,
            )

        add_review(0)
        self.client.force_login(viewer)
        profile_url = reverse("tutors:public_profile", args=(self.tutor.public_id,))
        with CaptureQueriesContext(connection) as one_item:
            first_response = self.client.get(profile_url)
        self.assertEqual(first_response.status_code, 200)

        for index in range(1, 8):
            add_review(index)
        with CaptureQueriesContext(connection) as many_items:
            many_response = self.client.get(profile_url)
        self.assertEqual(many_response.status_code, 200)
        self.assertEqual(len(one_item), len(many_items))

    def test_public_reviews_are_newest_first_and_paginated(self):
        for index in range(11):
            reviewer = self.create_adult(
                f"community.review.page{index}@example.com",
            )
            Review.objects.create(
                tutor=self.tutor,
                reviewer=reviewer,
                rating=(index % 5) + 1,
                text=f"Review {index}.",
            )

        profile_url = reverse("tutors:public_profile", args=(self.tutor.public_id,))
        first = self.client.get(profile_url)
        first_page = first.context["reviews"]
        self.assertEqual(first_page.paginator.count, 11)
        self.assertEqual(first_page.paginator.per_page, 10)
        self.assertEqual(
            [review.pk for review in first_page.object_list],
            list(
                Review.objects.filter(tutor=self.tutor)
                .order_by("-created_at", "-pk")
                .values_list("pk", flat=True)[:10]
            ),
        )

        second = self.client.get(f"{profile_url}?reviews_page=2")
        self.assertEqual(len(second.context["reviews"].object_list), 1)
        self.assertEqual(second.context["profile"].review_count, 11)


class ReportSubmissionTests(CommunityFixtureMixin, TestCase):
    def test_unverified_unlinked_minor_can_report_profile_and_shared_person(self):
        self.client.force_login(self.reporter)
        profile_url = reverse(
            "community:report_tutor",
            args=(self.tutor.public_id,),
        )
        response = self.client.get(profile_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "If a child is in immediate danger, call 999.")
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                profile_url,
                {
                    "category": Report.Category.SAFEGUARDING,
                    "details": "I am concerned about an interaction.",
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Report submitted")
        self.assertContains(response, 'class="surface-panel report-submitted-panel"')
        self.assertContains(response, "The moderation team will review")
        self.assertContains(response, "Return to the home page")
        report = Report.objects.get()
        self.assertEqual(report.reporter, self.reporter)
        self.assertEqual(report.target, self.tutor)
        self.assertEqual(report.category, Report.Category.SAFEGUARDING)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("/notifications/", mail.outbox[0].body)
        self.assertNotIn(report.details, mail.outbox[0].body)

        self.create_lesson()
        person_url = reverse(
            "community:report_person",
            args=(self.tutor_user.pk,),
        )
        response = self.client.post(
            person_url,
            {
                "category": Report.Category.CONDUCT,
                "details": "A concern about the lesson.",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Report.objects.count(), 2)
        self.assertEqual(Report.objects.latest("pk").target, self.tutor_user)

    def test_people_without_a_shared_lesson_and_self_reports_are_refused(self):
        unrelated = User.objects.create_user(
            email="community.unrelated@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
        )
        self.client.force_login(self.reporter)
        response = self.client.get(
            reverse("community:report_person", args=(unrelated.pk,)),
        )
        self.assertEqual(response.status_code, 403)
        response = self.client.get(
            reverse("community:report_person", args=(self.reporter.pk,)),
        )
        self.assertEqual(response.status_code, 403)
        with self.assertRaises(ReportSubmissionError):
            submit_report(
                reporter=self.reporter,
                target=unrelated,
                category=Report.Category.OTHER,
                details="Not connected.",
            )

    def test_current_parent_of_a_lesson_student_can_report_the_tutor(self):
        child = self.create_student(
            "community.linked.child@example.com",
            timezone.localdate() - timedelta(days=12 * 365),
        )
        parent = User.objects.create_user(
            email="community.linked.parent@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        ParentLink.objects.create(
            student=child,
            parent=parent,
            status=ParentLink.Status.APPROVED,
            decided_at=timezone.now(),
        )
        self.create_lesson(student=child)
        self.client.force_login(parent)
        response = self.client.post(
            reverse("community:report_person", args=(self.tutor_user.pk,)),
            {
                "category": Report.Category.SAFETY,
                "details": "Concern about a lesson interaction.",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Report.objects.get().reporter, parent)

    def test_report_rate_limit_applies_across_targets_and_form_rejects_invalid_details(self):
        for index in range(5):
            submit_report(
                reporter=self.reporter,
                target=self.tutor,
                category=Report.Category.OTHER,
                details=f"Report {index}",
            )
        with self.assertRaisesMessage(ReportSubmissionError, "report limit"):
            submit_report(
                reporter=self.reporter,
                target=self.tutor,
                category=Report.Category.OTHER,
                details="One too many.",
            )

        self.client.force_login(self.reporter)
        response = self.client.post(
            reverse("community:report_tutor", args=(self.tutor.public_id,)),
            {
                "category": "INVALID",
                "details": "   ",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Report.objects.count(), 5)

    def test_reports_are_private_and_safeguarding_is_prioritized_for_staff(self):
        regular = submit_report(
            reporter=self.reporter,
            target=self.tutor,
            category=Report.Category.OTHER,
            details="General concern.",
        )
        safeguarding = submit_report(
            reporter=self.reporter,
            target=self.tutor,
            category=Report.Category.SAFEGUARDING,
            details="Sensitive safeguarding details.",
        )
        self.client.force_login(self.reporter)
        self.assertEqual(
            self.client.get(reverse("community:staff_reports")).status_code,
            403,
        )
        self.assertNotEqual(
            self.client.get(
                reverse("admin:community_report_change", args=(regular.pk,)),
            ).status_code,
            200,
        )
        self.client.force_login(self.staff)
        response = self.client.get(reverse("community:staff_reports"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [report.pk for report in response.context["reports"]],
            [safeguarding.pk, regular.pk],
        )
        self.assertContains(response, safeguarding.details)
        self.assertContains(response, "Report queue")
        self.assertContains(response, 'class="card staff-report"')
        self.assertContains(response, "Safeguarding priority")
        self.assertContains(response, "Reported item")
        self.assertContains(response, "Update status and notes")
        self.assertNotContains(response, self.reporter.email)


class ModerationTests(CommunityFixtureMixin, TestCase):
    def test_hidden_profile_is_removed_from_search_favourites_and_direct_page(self):
        Favourite.objects.create(user=self.reporter, tutor=self.tutor)
        self.client.force_login(self.reporter)
        profile_url = reverse(
            "tutors:public_profile",
            args=(self.tutor.public_id,),
        )
        self.assertEqual(self.client.get(profile_url).status_code, 200)
        self.assertContains(
            self.client.get(reverse("tutors:search")),
            "Community",
        )
        self.assertContains(
            self.client.get(reverse("tutors:my_favourites")),
            "Community",
        )

        hide_tutor_profile(
            profile_id=self.tutor.pk,
            actor=self.staff,
            reason="A report is being investigated.",
        )
        self.tutor.refresh_from_db()
        self.assertFalse(self.tutor.is_published)
        self.assertTrue(self.tutor.is_hidden)
        self.assertEqual(self.client.get(profile_url).status_code, 404)
        self.assertNotContains(self.client.get(reverse("tutors:search")), "Community")
        self.assertNotContains(
            self.client.get(reverse("tutors:my_favourites")),
            "Community",
        )
        self.assertEqual(
            ModerationAuditEntry.objects.filter(
                action=ModerationAuditEntry.Action.PROFILE_HIDDEN,
            ).count(),
            1,
        )

    def test_tutor_cannot_republish_a_hidden_profile(self):
        self.tutor.is_hidden = True
        self.tutor.is_published = False
        self.tutor.save(update_fields=("is_hidden", "is_published"))
        self.client.force_login(self.tutor_user)
        response = self.client.post(
            reverse("tutors:edit_profile"),
            {
                "summary": "A tutor for mathematics",
                "about": "I teach mathematics to learners.",
                "teaches_online": "on",
                "teaches_in_person": "",
                "town": "",
                "is_published": "on",
                "confirm_adult": "on",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("cannot be republished", str(response.context["form"].errors))
        self.tutor.refresh_from_db()
        self.assertFalse(self.tutor.is_published)

    def test_suspension_blocks_access_cancels_parent_bookings_and_restores_prior_state(self):
        child = self.create_student(
            "community.child@example.com",
            timezone.localdate() - timedelta(days=12 * 365),
        )
        parent = User.objects.create_user(
            email="community.parent@example.com",
            role=User.Role.PARENT,
            password="Valid-password-123",
        )
        ParentLink.objects.create(
            student=child,
            parent=parent,
            status=ParentLink.Status.APPROVED,
            decided_at=timezone.now(),
        )
        booked_for_child = self.create_lesson(
            booked_by=parent,
            student=child,
            status=Lesson.Status.CONFIRMED,
        )
        pending = RescheduleRequest.objects.create(
            lesson=booked_for_child,
            new_start_at=booked_for_child.start_at + timedelta(days=1),
            reason="Move the lesson.",
            proposed_by=parent,
        )
        unaffected = self.create_lesson(
            student=self.reporter,
            status=Lesson.Status.CONFIRMED,
            days_ahead=5,
        )
        self.client.force_login(parent)
        self.assertEqual(self.client.get(reverse("accounts:dashboard")).status_code, 302)

        with self.captureOnCommitCallbacks(execute=True):
            suspended = suspend_account(
                user_id=parent.pk,
                actor=self.staff,
                reason="Repeated policy violations.",
            )
        self.assertTrue(suspended.is_suspended)
        self.assertFalse(suspended.is_active)
        booked_for_child.refresh_from_db()
        unaffected.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(booked_for_child.status, Lesson.Status.CANCELLED)
        self.assertTrue(booked_for_child.is_system_cancellation)
        self.assertEqual(booked_for_child.cancellation_reason, SYSTEM_CANCELLATION_REASON)
        self.assertEqual(pending.status, RescheduleRequest.Status.CANCELLED)
        self.assertEqual(unaffected.status, Lesson.Status.CONFIRMED)
        self.assertEqual(len(mail.outbox), 2)
        self.assertCountEqual(
            [message.to[0] for message in mail.outbox],
            [self.tutor_user.email, child.email],
        )
        self.assertEqual(
            self.client.get(reverse("accounts:dashboard")).status_code,
            302,
        )

        restored = restore_account(
            user_id=parent.pk,
            actor=self.staff,
            reason="Review is complete.",
        )
        self.assertFalse(restored.is_suspended)
        self.assertTrue(restored.is_active)
        actions = ModerationAuditEntry.objects.filter(
            target_object_id=parent.pk,
            target_content_type=ContentType.objects.get_for_model(parent),
        )
        self.assertEqual(actions.count(), 2)
        self.assertEqual(
            set(actions.values_list("action", flat=True)),
            {
                ModerationAuditEntry.Action.ACCOUNT_SUSPENDED,
                ModerationAuditEntry.Action.ACCOUNT_RESTORED,
            },
        )

    def test_suspending_a_tutor_or_student_cancels_only_their_future_open_lessons(self):
        tutor_future = self.create_lesson(
            student=self.reporter,
            status=Lesson.Status.REQUESTED,
            days_ahead=4,
        )
        tutor_past = self.create_lesson(
            student=self.reporter,
            status=Lesson.Status.CONFIRMED,
            days_ahead=-2,
        )
        suspend_account(
            user_id=self.tutor_user.pk,
            actor=self.staff,
            reason="A review requires a temporary suspension.",
        )
        tutor_future.refresh_from_db()
        tutor_past.refresh_from_db()
        self.assertEqual(tutor_future.status, Lesson.Status.CANCELLED)
        self.assertEqual(tutor_past.status, Lesson.Status.CONFIRMED)

        another_tutor = User.objects.create_user(
            email="community.other.tutor@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            email_verified_at=timezone.now(),
        )
        student_future = Lesson.objects.create(
            tutor=another_tutor.tutor_profile,
            student=self.reporter,
            booked_by=self.reporter,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=timezone.now() + timedelta(days=5),
            duration_minutes=60,
            price_per_hour=Decimal("35.00"),
            amount=Decimal("35.00"),
            status=Lesson.Status.CONFIRMED,
        )
        student_declined = Lesson.objects.create(
            tutor=another_tutor.tutor_profile,
            student=self.reporter,
            booked_by=self.reporter,
            subject=self.subject,
            level=TeachingLevel.GCSE,
            start_at=timezone.now() + timedelta(days=6),
            duration_minutes=60,
            price_per_hour=Decimal("35.00"),
            amount=Decimal("35.00"),
            status=Lesson.Status.DECLINED,
        )
        suspend_account(
            user_id=self.reporter.pk,
            actor=self.staff,
            reason="A review requires a temporary suspension.",
        )
        student_future.refresh_from_db()
        student_declined.refresh_from_db()
        self.assertEqual(student_future.status, Lesson.Status.CANCELLED)
        self.assertEqual(student_declined.status, Lesson.Status.DECLINED)

    def test_restoring_an_account_that_was_inactive_does_not_reactivate_it(self):
        dormant = User.objects.create_user(
            email="community.dormant@example.com",
            role=User.Role.STUDENT,
            password="Valid-password-123",
            is_active=False,
        )
        suspend_account(
            user_id=dormant.pk,
            actor=self.staff,
            reason="Review required.",
        )
        restored = restore_account(
            user_id=dormant.pk,
            actor=self.staff,
            reason="Review complete.",
        )
        self.assertFalse(restored.is_suspended)
        self.assertFalse(restored.is_active)

    def test_only_permitted_staff_can_hide_profiles_or_suspend_accounts(self):
        unprivileged_staff = User.objects.create_user(
            email="community.unprivileged.staff@example.com",
            role=User.Role.TUTOR,
            password="Valid-password-123",
            is_staff=True,
        )
        with self.assertRaises(ModerationActionError):
            hide_tutor_profile(
                profile_id=self.tutor.pk,
                actor=unprivileged_staff,
                reason="Not authorized.",
            )
        with self.assertRaises(ModerationActionError):
            suspend_account(
                user_id=self.reporter.pk,
                actor=unprivileged_staff,
                reason="Not authorized.",
            )
