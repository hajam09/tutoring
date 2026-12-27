import json
import zipfile
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import (
    DataExportAudit,
    DeletionRequest,
    LegalAcceptance,
    ParentLink,
)
from community.models import (
    CommunityComment,
    ContactEnquiry,
    Reaction,
    Report,
    Review,
    TutorQuestion,
)
from bookings.models import Lesson
from tutors.models import BadgeType, Subject, TutorBadge, TutorQualification

User = get_user_model()


class DataProtectionTests(TestCase):
    def setUp(self):
        self.media = TemporaryDirectory()
        self.private_media = TemporaryDirectory()
        self.addCleanup(self.media.cleanup)
        self.addCleanup(self.private_media.cleanup)
        override = override_settings(
            MEDIA_ROOT=self.media.name,
            PRIVATE_MEDIA_ROOT=self.private_media.name,
            REQUIRE_CURRENT_LEGAL_ACCEPTANCE=False,
        )
        override.enable()
        self.addCleanup(override.disable)

    def make_user(self, email, role, *, password="Valid-password-123", **fields):
        return User.objects.create_user(
            email=email,
            role=role,
            password=password,
            email_verified_at=timezone.now(),
            **fields,
        )

    def create_parent_child(self, *, age=10):
        today = timezone.localdate()
        child = self.make_user(
            "child@example.com",
            User.Role.STUDENT,
            first_name="Casey",
            last_name="Child",
        )
        child.student_profile.date_of_birth = date(today.year - age, today.month, today.day)
        child.student_profile.save(update_fields=("date_of_birth",))
        parent = self.make_user(
            "parent@example.com",
            User.Role.PARENT,
            first_name="Pat",
            last_name="Parent",
        )
        link = ParentLink.objects.create(
            student=child,
            parent=parent,
            status=ParentLink.Status.APPROVED,
            decided_at=timezone.now(),
            consent_given_at=timezone.now(),
            consent_given_by=parent,
        )
        return parent, child, link

    def test_terms_are_versioned_and_authenticated_users_must_reaccept_changes(self):
        user = self.make_user("terms@example.com", User.Role.TUTOR)
        self.client.force_login(user)

        with override_settings(REQUIRE_CURRENT_LEGAL_ACCEPTANCE=True):
            response = self.client.get(reverse("accounts:profile"))
            self.assertRedirects(response, reverse("accounts:accept_legal"))
            accepted = self.client.post(
                reverse("accounts:accept_legal"),
                {"accept_legal": "on"},
            )
            self.assertEqual(accepted.status_code, 302)
            self.assertTrue(
                LegalAcceptance.objects.filter(
                    user=user,
                    terms_version="placeholder-1",
                    privacy_version="placeholder-1",
                ).exists()
            )
            self.assertEqual(
                self.client.get(reverse("accounts:profile")).status_code,
                200,
            )

            with override_settings(TERMS_VERSION="placeholder-2"):
                response = self.client.get(reverse("accounts:profile"))
                self.assertRedirects(response, reverse("accounts:accept_legal"))
                self.client.post(
                    reverse("accounts:accept_legal"),
                    {"accept_legal": "on"},
                )
                self.assertTrue(
                    LegalAcceptance.objects.filter(
                        user=user,
                        terms_version="placeholder-2",
                        privacy_version="placeholder-1",
                    ).exists()
                )

    def test_under_13_user_must_get_new_version_accepted_by_parent(self):
        parent, child, _ = self.create_parent_child()
        LegalAcceptance.objects.create(
            user=parent,
            accepted_by=parent,
            terms_version="placeholder-1",
            privacy_version="placeholder-1",
        )
        LegalAcceptance.objects.create(
            user=child,
            accepted_by=parent,
            terms_version="placeholder-1",
            privacy_version="placeholder-1",
        )
        self.client.force_login(child)

        with override_settings(
            REQUIRE_CURRENT_LEGAL_ACCEPTANCE=True,
            PRIVACY_NOTICE_VERSION="placeholder-2",
        ):
            response = self.client.get(reverse("accounts:profile"))
            self.assertRedirects(
                response,
                reverse("accounts:child_legal_required"),
            )
            self.assertEqual(
                self.client.get(
                    reverse("accounts:child_legal_required")
                ).status_code,
                200,
            )

            self.client.force_login(parent)
            response = self.client.get(
                reverse("accounts:accept_child_legal", args=(child.pk,))
            )
            self.assertRedirects(response, reverse("accounts:accept_legal"))
            self.client.post(
                reverse("accounts:accept_legal"),
                {"accept_legal": "on"},
            )
            self.client.post(
                reverse(
                    "accounts:accept_child_legal",
                    args=(child.pk,),
                ),
                {"accept_legal": "on"},
            )
            child_acceptance = LegalAcceptance.objects.filter(user=child).latest(
                "accepted_at",
            )
            self.assertEqual(child_acceptance.accepted_by, parent)
            self.assertEqual(child_acceptance.privacy_version, "placeholder-2")

            self.client.force_login(child)
            self.assertEqual(
                self.client.get(reverse("accounts:profile")).status_code,
                200,
            )

    def test_public_legal_pages_are_clearly_marked_placeholders(self):
        terms = self.client.get(reverse("accounts:terms"))
        privacy = self.client.get(reverse("accounts:privacy"))

        self.assertEqual(terms.status_code, 200)
        self.assertContains(terms, "PLACEHOLDER")
        self.assertContains(terms, "Version placeholder-1")
        self.assertEqual(privacy.status_code, 200)
        self.assertContains(privacy, "PLACEHOLDER")

    def test_export_requires_password_and_includes_owned_data_and_uploads(self):
        user = self.make_user(
            "export@example.com",
            User.Role.STUDENT,
            first_name="Export",
            last_name="Student",
            password="Correct-password-987!",
        )
        user.picture.save("photo.png", ContentFile(b"student-photo"), save=True)
        LegalAcceptance.objects.create(
            user=user,
            accepted_by=user,
            terms_version="v1",
            privacy_version="p1",
        )
        report = Report.objects.create(
            reporter=user,
            target_content_type=ContentType.objects.get_for_model(User),
            target_object_id=user.pk,
            category=Report.Category.SAFEGUARDING,
            details="Private safeguarding report text.",
        )
        self.client.force_login(user)
        url = reverse("accounts:export_data")

        rejected = self.client.post(url, {"password": "incorrect"})
        self.assertEqual(rejected.status_code, 200)
        self.assertEqual(DataExportAudit.objects.count(), 0)

        response = self.client.post(
            url,
            {"password": "Correct-password-987!"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")
        with zipfile.ZipFile(BytesIO(response.content)) as archive:
            self.assertIn("account-data.json", archive.namelist())
            self.assertEqual(
                archive.read("uploads/profile-picture"),
                b"student-photo",
            )
            exported = json.loads(archive.read("account-data.json"))
        self.assertEqual(exported["account"]["email"], user.email)
        self.assertTrue(exported["safeguarding_reports_excluded"])
        self.assertNotIn(report.details, response.content.decode("latin1"))
        audit = DataExportAudit.objects.get()
        self.assertTrue(audit.safeguarding_data_flagged)

    def test_parent_can_export_only_a_currently_linked_child_under_13(self):
        parent, child, _ = self.create_parent_child()
        other = self.make_user("other-child@example.com", User.Role.STUDENT)
        self.client.force_login(parent)
        url = reverse("accounts:export_data")

        response = self.client.post(
            f"{url}?child_id={child.pk}",
            {
                "child_id": child.pk,
                "password": "Valid-password-123",
            },
        )
        self.assertEqual(response.status_code, 200)
        with zipfile.ZipFile(BytesIO(response.content)) as archive:
            exported = json.loads(archive.read("account-data.json"))
        self.assertEqual(exported["account"]["email"], child.email)
        self.assertNotIn(other.email, response.content.decode("latin1"))

    def test_contact_enquiries_are_exported_by_email_and_deleted_with_the_account(self):
        user = self.make_user("contact-export@example.com", User.Role.STUDENT)
        enquiry = ContactEnquiry.objects.create(
            name="Student Example",
            email=user.email,
            subject="A private question",
            message="Please help with my account.",
        )
        ContactEnquiry.objects.create(
            name="Another Person",
            email="someone-else@example.com",
            subject="Unrelated",
            message="Do not export this.",
        )
        self.client.force_login(user)
        response = self.client.post(
            reverse("accounts:export_data"),
            {"password": "Valid-password-123"},
        )
        self.assertEqual(response.status_code, 200)
        with zipfile.ZipFile(BytesIO(response.content)) as archive:
            exported = json.loads(archive.read("account-data.json"))
        self.assertEqual(
            [item["subject"] for item in exported["contact_enquiries"]],
            [enquiry.subject],
        )

        deletion_request = DeletionRequest.objects.create(user=user)
        admin = User.objects.create_superuser(
            email="contact-export-admin@example.com",
            password="Valid-password-123",
        )
        from accounts.data_protection import review_deletion_request

        review_deletion_request(
            deletion_request.pk,
            admin,
            DeletionRequest.Status.APPROVED,
        )
        self.assertFalse(
            ContactEnquiry.objects.filter(email__iexact=user.email).exists()
        )

    def test_tutor_questions_are_exported_only_for_the_account_owner(self):
        student = self.make_user("question-export@example.com", User.Role.STUDENT)
        other_student = self.make_user(
            "other-question-export@example.com",
            User.Role.STUDENT,
        )
        tutor = self.make_user("question-export-tutor@example.com", User.Role.TUTOR)
        subject = Subject.objects.create(name="Question export subject")
        own_question = TutorQuestion.objects.create(
            tutor=tutor.tutor_profile,
            asker=student,
            subject=subject,
            question="How do you teach fractions?",
            answer="With practical examples.",
            answered_at=timezone.now(),
        )
        own_comment = CommunityComment.objects.create(
            question=own_question,
            author=student,
            body="My own question follow-up.",
        )
        Reaction.objects.create(
            user=student,
            target=own_question,
            reaction=Reaction.Kind.LIKE,
        )
        Reaction.objects.create(
            user=student,
            target=own_comment,
            reaction=Reaction.Kind.DISLIKE,
        )
        TutorQuestion.objects.create(
            tutor=tutor.tutor_profile,
            asker=other_student,
            subject=subject,
            question="Do not export another student's question.",
        )
        self.client.force_login(student)

        response = self.client.post(
            reverse("accounts:export_data"),
            {"password": "Valid-password-123"},
        )
        with zipfile.ZipFile(BytesIO(response.content)) as archive:
            json_data = archive.read("account-data.json").decode("utf-8")
            exported = json.loads(json_data)
        self.assertEqual(len(exported["tutor_questions"]), 1)
        self.assertEqual(
            exported["tutor_questions"][0]["question"],
            own_question.question,
        )
        self.assertNotIn(
            "Do not export another student's question.",
            json_data,
        )
        self.assertEqual(len(exported["comments"]), 1)
        self.assertEqual(
            exported["comments"][0]["body"],
            own_comment.body,
        )
        self.assertEqual(len(exported["reactions"]), 2)

    def test_reviews_are_exported_and_anonymized_when_reviewer_is_deleted(self):
        from accounts.data_protection import (
            _user_export,
            create_deletion_request,
            review_deletion_request,
        )

        reviewer = self.make_user("review-export@example.com", User.Role.STUDENT)
        tutor = self.make_user("review-export-tutor@example.com", User.Role.TUTOR)
        review = Review.objects.create(
            tutor=tutor.tutor_profile,
            reviewer=reviewer,
            rating=4,
            text="Clear explanations.",
        )
        CommunityComment.objects.create(
            review=review,
            author=reviewer,
            body="This review helped.",
        )
        self.assertEqual(_user_export(reviewer)["reviews"][0]["text"], "Clear explanations.")
        self.assertEqual(
            _user_export(reviewer)["comments"][0]["target"]["type"],
            "review",
        )
        self.assertEqual(_user_export(tutor)["reviews"], [])

        deletion_request = create_deletion_request(reviewer)
        admin = User.objects.create_superuser(
            email="review-export-admin@example.com",
            password="Valid-password-123",
        )
        review_deletion_request(
            deletion_request.pk,
            admin,
            DeletionRequest.Status.APPROVED,
        )
        review.refresh_from_db()
        self.assertIsNone(review.reviewer_id)
        self.assertTrue(review.hidden)
        self.assertEqual(review.text, "[Review removed after account deletion.]")

    def test_parent_child_export_denies_adult_and_lapsed_links(self):
        parent, child, link = self.create_parent_child(age=16)
        self.client.force_login(parent)
        url = reverse("accounts:export_data")
        self.assertEqual(
            self.client.get(f"{url}?child_id={child.pk}").status_code,
            404,
        )
        child.student_profile.date_of_birth = date(
            timezone.localdate().year - 10,
            timezone.localdate().month,
            timezone.localdate().day,
        )
        child.student_profile.save(update_fields=("date_of_birth",))
        link.status = ParentLink.Status.ENDED
        link.ended_at = timezone.now()
        link.save()
        self.assertEqual(
            self.client.get(f"{url}?child_id={child.pk}").status_code,
            404,
        )

    def test_tutor_export_contains_private_qualification_and_badge_uploads(self):
        tutor = self.make_user(
            "tutor-export@example.com",
            User.Role.TUTOR,
            password="Correct-password-987!",
        )
        subject = Subject.objects.create(name="Export subject")
        qualification = TutorQualification.objects.create(
            tutor=tutor.tutor_profile,
            subject=subject,
            level=TutorQualification.Level.GCSE,
            certificate=SimpleUploadedFile(
                "qualification.pdf",
                b"%PDF-1.4\nqualification",
                content_type="application/pdf",
            ),
        )
        badge_type = BadgeType.objects.create(
            code="EXPORT_BADGE",
            name="Export badge",
            description="For export test.",
            evidence_guidance="Evidence.",
        )
        badge = TutorBadge.objects.create(
            tutor=tutor.tutor_profile,
            badge_type=badge_type,
            evidence=SimpleUploadedFile(
                "evidence.pdf",
                b"%PDF-1.4\nbadge evidence",
                content_type="application/pdf",
            ),
        )
        self.client.force_login(tutor)

        response = self.client.post(
            reverse("accounts:export_data"),
            {"password": "Correct-password-987!"},
        )

        with zipfile.ZipFile(BytesIO(response.content)) as archive:
            members = archive.namelist()
            qualification_member = next(
                name for name in members if name.startswith("uploads/qualification-")
            )
            badge_member = next(
                name for name in members if name.startswith("uploads/badge-evidence-")
            )
            self.assertEqual(
                archive.read(qualification_member),
                b"%PDF-1.4\nqualification",
            )
            self.assertEqual(
                archive.read(badge_member),
                b"%PDF-1.4\nbadge evidence",
            )

    def test_parent_can_withdraw_under_13_consent_and_future_lessons_are_cancelled(self):
        parent, child, link = self.create_parent_child()
        tutor = self.make_user("tutor@example.com", User.Role.TUTOR)
        subject = Subject.objects.create(name="Consent withdrawal")
        lesson = Lesson.objects.create(
            tutor=tutor.tutor_profile,
            student=child,
            booked_by=parent,
            subject=subject,
            level="gcse",
            start_at=timezone.now() + timedelta(days=5),
            duration_minutes=60,
            price_per_hour="30.00",
            amount="30.00",
        )
        self.client.force_login(parent)

        response = self.client.post(
            reverse("accounts:withdraw_child_consent", args=(child.pk,)),
            {"confirm": "on"},
        )

        self.assertEqual(response.status_code, 302)
        child.refresh_from_db()
        lesson.refresh_from_db()
        link.refresh_from_db()
        self.assertFalse(child.is_active)
        self.assertEqual(lesson.status, Lesson.Status.CANCELLED)
        self.assertEqual(link.consent_withdrawn_by, parent)
        self.assertIsNotNone(link.consent_withdrawn_at)

    def test_deletion_approval_cancels_lessons_deletes_uploads_and_anonymises(self):
        parent, child, _ = self.create_parent_child()
        child.picture.save("child.png", ContentFile(b"child-photo"), save=True)
        picture_path = child.picture.path
        tutor = self.make_user("tutor@example.com", User.Role.TUTOR)
        subject = Subject.objects.create(name="Deletion test")
        lesson = Lesson.objects.create(
            tutor=tutor.tutor_profile,
            student=child,
            booked_by=parent,
            subject=subject,
            level="gcse",
            start_at=timezone.now() + timedelta(days=8),
            duration_minutes=60,
            price_per_hour="35.00",
            amount="35.00",
        )
        question = TutorQuestion.objects.create(
            tutor=tutor.tutor_profile,
            asker=child,
            subject=subject,
            question="Delete this child-authored question.",
            answer="A tutor answer.",
            answered_at=timezone.now(),
        )
        question_comment = CommunityComment.objects.create(
            question=question,
            author=child,
            body="A comment to remove.",
        )
        reply = CommunityComment.objects.create(
            question=question,
            author=tutor,
            parent=question_comment,
            body="A reply which must keep its placeholder parent.",
        )
        Reaction.objects.create(
            user=child,
            target=question_comment,
            reaction=Reaction.Kind.LIKE,
        )
        deletion_request = DeletionRequest.objects.create(
            user=child,
            requested_by=parent,
        )
        report = Report.objects.create(
            reporter=child,
            target_content_type=ContentType.objects.get_for_model(User),
            target_object_id=child.pk,
            category=Report.Category.SAFEGUARDING,
            details="Retained for staff safeguarding review.",
        )
        ContactEnquiry.objects.create(
            name=child.get_full_name(),
            email=child.email,
            subject="Child account question",
            message="Delete this personal enquiry with the account.",
        )
        admin = User.objects.create_superuser(
            email="admin@example.com",
            password="Valid-password-123",
        )
        self.client.force_login(admin)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse(
                    "accounts:review_deletion_request",
                    args=(deletion_request.pk,),
                ),
                {
                    "decision": DeletionRequest.Status.APPROVED,
                    "review_note": "Approved",
                    "confirm": "on",
                },
            )

        self.assertEqual(response.status_code, 302)
        child.refresh_from_db()
        child.student_profile.refresh_from_db()
        lesson.refresh_from_db()
        question.refresh_from_db()
        question_comment.refresh_from_db()
        deletion_request.refresh_from_db()
        report.refresh_from_db()
        self.assertFalse(child.is_active)
        self.assertEqual(child.first_name, "Deleted")
        self.assertEqual(child.last_name, "Account")
        self.assertTrue(child.email.endswith("@invalid.invalid"))
        self.assertIsNone(child.student_profile.date_of_birth)
        self.assertFalse(Path(picture_path).exists())
        self.assertEqual(lesson.status, Lesson.Status.CANCELLED)
        self.assertIsNone(question.asker_id)
        self.assertEqual(
            question.question,
            "[Question removed after account deletion.]",
        )
        self.assertFalse(question.answer)
        self.assertTrue(question.hidden)
        self.assertTrue(question_comment.deleted)
        self.assertEqual(question_comment.body, "")
        self.assertIsNone(question_comment.author_id)
        self.assertTrue(CommunityComment.objects.filter(pk=reply.pk).exists())
        self.assertFalse(Reaction.objects.filter(user=child).exists())
        self.assertEqual(deletion_request.status, DeletionRequest.Status.APPROVED)
        self.assertIsNone(deletion_request.user_id)
        self.assertIsNone(report.reporter_id)
        self.assertEqual(report.details, "Retained for staff safeguarding review.")
        self.assertFalse(
            ContactEnquiry.objects.filter(email__iexact="child@example.com").exists()
        )

    def test_tutor_deletion_removes_qualification_and_badge_files(self):
        tutor = self.make_user(
            "tutor-delete@example.com",
            User.Role.TUTOR,
        )
        subject = Subject.objects.create(name="Delete files")
        qualification = TutorQualification.objects.create(
            tutor=tutor.tutor_profile,
            subject=subject,
            level=TutorQualification.Level.GCSE,
            certificate=SimpleUploadedFile(
                "qualification.pdf",
                b"%PDF-1.4\nqualification",
                content_type="application/pdf",
            ),
        )
        qualification_name = qualification.certificate.name
        badge_type = BadgeType.objects.create(
            code="DELETE_BADGE",
            name="Delete badge",
            description="For deletion test.",
            evidence_guidance="Evidence.",
        )
        badge = TutorBadge.objects.create(
            tutor=tutor.tutor_profile,
            badge_type=badge_type,
            evidence=SimpleUploadedFile(
                "evidence.pdf",
                b"%PDF-1.4\nbadge",
                content_type="application/pdf",
            ),
        )
        badge_name = badge.evidence.name
        deletion_request = DeletionRequest.objects.create(
            user=tutor,
            requested_by=tutor,
        )
        admin = User.objects.create_superuser(
            email="reviewer@example.com",
            password="Valid-password-123",
        )
        self.client.force_login(admin)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse(
                    "accounts:review_deletion_request",
                    args=(deletion_request.pk,),
                ),
                {
                    "decision": DeletionRequest.Status.APPROVED,
                    "confirm": "on",
                },
            )

        self.assertEqual(response.status_code, 302)
        tutor.refresh_from_db()
        tutor.tutor_profile.refresh_from_db()
        badge.refresh_from_db()
        self.assertFalse(tutor.is_active)
        self.assertFalse(tutor.tutor_profile.is_published)
        self.assertFalse(qualification.certificate.storage.exists(qualification_name))
        self.assertFalse(badge.evidence.storage.exists(badge_name))
        self.assertFalse(badge.evidence)

