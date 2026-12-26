from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core import mail
from django.test import TestCase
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

from .models import ModerationAuditEntry, Report
from .services import (
    ModerationActionError,
    ReportSubmissionError,
    hide_tutor_profile,
    restore_account,
    staff_report_queryset,
    submit_report,
    suspend_account,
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
        report = Report.objects.get()
        self.assertEqual(report.reporter, self.reporter)
        self.assertEqual(report.target, self.tutor)
        self.assertEqual(report.category, Report.Category.SAFEGUARDING)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(str(report.pk), mail.outbox[0].body)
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
        self.assertEqual(len(mail.outbox), 1)
        self.assertCountEqual(
            mail.outbox[0].to,
            [self.tutor_user.email, parent.email, child.email],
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
