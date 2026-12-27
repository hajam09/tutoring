import hashlib
import hmac
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import (
    Avg,
    Case,
    Count,
    F,
    IntegerField,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils import timezone

from accounts.services import get_approved_children
from accounts.permissions import can_interact
from accounts.models import ParentLink
from bookings.models import Lesson
from tutors.models import Subject, TutorProfile, validate_public_tutor_text
from tutors.services import has_valid_badge

from .models import (
    ContactEnquiry,
    CommunityComment,
    Conversation,
    Message,
    ModerationAuditEntry,
    Reaction,
    Report,
    Review,
    SubmissionRateLimit,
    StaffConversationAccessAudit,
    TutorQuestion,
)

User = get_user_model()
REPORT_LIMIT_PER_HOUR = 5
REPORT_WINDOW = timedelta(hours=1)
CONTACT_LIMIT_PER_HOUR = 5
QUESTION_LIMIT_PER_HOUR = 5
MESSAGE_LIMIT_PER_HOUR = 20


class ReportSubmissionError(Exception):
    pass


class ModerationActionError(Exception):
    pass


class ContactSubmissionError(Exception):
    pass


class TutorQuestionError(Exception):
    pass


class ReviewActionError(Exception):
    pass


class MessagingError(Exception):
    pass


def conversation_visible_to_user(conversation, user):
    if (
        not user.is_authenticated
        or not user.is_active
        or user.is_suspended
        or not can_interact(user)
        or not _can_post(conversation.student)
    ):
        return False
    if user.role == User.Role.TUTOR:
        return conversation.tutor.user_id == user.pk
    if user.role == User.Role.STUDENT:
        return conversation.student_id == user.pk
    return (
        user.role == User.Role.PARENT
        and get_approved_children(user)
        .filter(pk=conversation.student_id)
        .exists()
    )


def tutor_can_start_conversation(tutor, student):
    return (
        _can_post(student)
        and can_interact(student)
        and Lesson.objects.filter(
            tutor=tutor,
            student=student,
            status__in=(Lesson.Status.CONFIRMED, Lesson.Status.COMPLETED),
        )
        .exists()
    )


def get_or_create_conversation(*, tutor, student, actor):
    if (
        student.role != User.Role.STUDENT
        or tutor.user.role != User.Role.TUTOR
        or not _can_post(actor)
        or not _can_post(student)
    ):
        raise MessagingError("You cannot start a conversation at this time.")
    if not can_interact(student):
        raise MessagingError("This student cannot use messaging right now.")

    existing = Conversation.objects.filter(
        tutor=tutor,
        student=student,
    ).first()
    if (
        existing is None
        and actor.role in {User.Role.STUDENT, User.Role.PARENT}
        and not TutorProfile.objects.publicly_visible().filter(pk=tutor.pk).exists()
    ):
        raise MessagingError("This tutor is not available for new conversations.")
    if actor.role == User.Role.TUTOR:
        if tutor.user_id != actor.pk:
            raise MessagingError("You cannot start this conversation.")
        if existing is None and not tutor_can_start_conversation(tutor, student):
            raise MessagingError(
                "Tutors can start conversations only with students from a confirmed or completed lesson."
            )
    elif actor.role == User.Role.STUDENT:
        if student.pk != actor.pk:
            raise MessagingError("You cannot start this conversation.")
    elif actor.role == User.Role.PARENT:
        if not get_approved_children(actor).filter(pk=student.pk).exists():
            raise MessagingError("You do not currently have access to this student.")
    else:
        raise MessagingError("You cannot start this conversation.")

    conversation, _ = Conversation.objects.get_or_create(
        tutor=tutor,
        student=student,
    )
    return conversation


def _message_notification_recipients(conversation, sender):
    recipients = [conversation.tutor.user, conversation.student]
    parent_candidates = User.objects.filter(
        child_links__student=conversation.student,
        child_links__status=ParentLink.Status.APPROVED,
        role=User.Role.PARENT,
        is_active=True,
        email_verified_at__isnull=False,
    ).distinct()
    for parent in parent_candidates:
        if get_approved_children(parent).filter(
            pk=conversation.student_id,
        ).exists():
            recipients.append(parent)
    return list(
        {
            recipient.pk: recipient
            for recipient in recipients
            if recipient.pk != sender.pk
        }.values()
    )


def send_message(*, conversation_id, sender, body):
    body = (body or "").strip()
    if not body or len(body) > 2000:
        raise MessagingError("Messages must contain up to 2000 characters.")
    try:
        validate_public_tutor_text(body)
    except ValidationError as error:
        raise MessagingError(
            "Do not include email addresses, phone numbers or links."
        ) from error

    with transaction.atomic():
        conversation = (
            Conversation.objects.select_for_update()
            .select_related(
                "tutor__user",
                "student__student_profile",
            )
            .filter(pk=conversation_id)
            .first()
        )
        if conversation is None:
            raise MessagingError("Conversation not found.")
        sender = User.objects.select_for_update().filter(pk=sender.pk).first()
        if (
            sender is None
            or not conversation_visible_to_user(conversation, sender)
            or not _can_post(sender)
            or not _can_post(conversation.tutor.user)
            or not _can_post(conversation.student)
            or not can_interact(conversation.student)
        ):
            raise MessagingError("You cannot send messages in this conversation.")

        if (
            conversation.student.student_profile.is_minor
            and not (
                has_valid_badge(conversation.tutor, "ENHANCED_DBS")
                and has_valid_badge(conversation.tutor, "IDENTITY")
            )
        ):
            raise MessagingError(
                "Messaging with a student under 18 requires current tutor checks."
            )

        if not consume_submission_rate_limit(
            scope="message_sender",
            key=str(sender.pk),
            limit=MESSAGE_LIMIT_PER_HOUR,
        ):
            raise MessagingError(
                "You have reached the message limit. Please try again later."
            )

        message = Message.objects.create(
            conversation=conversation,
            sender=sender,
            body=body,
        )
        conversation.save(update_fields=("updated_at",))

        from notifications.models import Notification
        from notifications.services import notify_users

        notify_users(
            recipients=_message_notification_recipients(conversation, sender),
            notification_type=Notification.Type.NEW_MESSAGE,
            safe_link=reverse(
                "community:conversation",
                args=(conversation.pk,),
            ),
            dedupe_key=f"conversation:{conversation.pk}:message:{message.pk}",
        )
        return message


def may_review_tutor(reviewer, tutor):
    if (
        not _can_post(reviewer)
        or tutor.user_id == reviewer.pk
        or not TutorProfile.objects.publicly_visible().filter(pk=tutor.pk).exists()
    ):
        return False

    completed_lessons = Lesson.objects.filter(
        tutor=tutor,
        status=Lesson.Status.COMPLETED,
    )
    if completed_lessons.filter(student=reviewer).exists():
        return True
    return (
        reviewer.role == User.Role.PARENT
        and completed_lessons.filter(
            student__in=get_approved_children(reviewer),
        ).exists()
    )


def annotate_public_review_stats(queryset):
    stats = (
        Review.objects.filter(
            tutor_id=OuterRef("pk"),
            hidden=False,
            reviewer__is_active=True,
            reviewer__is_suspended=False,
        )
        .order_by()
        .values("tutor_id")
        .annotate(average=Avg("rating"), count=Count("pk"))
    )
    return queryset.annotate(
        average_rating=Subquery(stats.values("average")[:1]),
        review_count=Coalesce(
            Subquery(stats.values("count")[:1]),
            Value(0),
        ),
    )


def _validate_review_content(rating, text):
    try:
        rating = int(rating)
    except (TypeError, ValueError) as error:
        raise ReviewActionError("Choose a rating from 1 to 5.") from error
    text = (text or "").strip()
    if rating not in range(1, 6):
        raise ReviewActionError("Choose a rating from 1 to 5.")
    if not text or len(text) > 2000:
        raise ReviewActionError("Enter a review of up to 2000 characters.")
    try:
        validate_public_tutor_text(text)
    except ValidationError as error:
        raise ReviewActionError(
            "Do not include personal information, email addresses, phone numbers or links."
        ) from error
    return rating, text


def create_review(*, tutor_id, reviewer, rating, text):
    if not _can_post(reviewer):
        raise ReviewActionError("You cannot post a review at this time.")
    rating, text = _validate_review_content(rating, text)
    try:
        with transaction.atomic():
            reviewer = User.objects.select_for_update().get(pk=reviewer.pk)
            tutor = (
                TutorProfile.objects.publicly_visible()
                .select_for_update()
                .filter(pk=tutor_id)
                .first()
            )
            if tutor is None or not may_review_tutor(reviewer, tutor):
                raise ReviewActionError(
                    "You can review a tutor after a completed lesson with them."
                )
            if Review.objects.filter(tutor=tutor, reviewer=reviewer).exists():
                raise ReviewActionError("You have already reviewed this tutor.")
            try:
                with transaction.atomic():
                    return Review.objects.create(
                        tutor=tutor,
                        reviewer=reviewer,
                        rating=rating,
                        text=text,
                    )
            except IntegrityError as error:
                raise ReviewActionError(
                    "You have already reviewed this tutor."
                ) from error
    except User.DoesNotExist as error:
        raise ReviewActionError("Your account is no longer available.") from error


def edit_review(*, review_id, reviewer, rating, text):
    if not _can_post(reviewer):
        raise ReviewActionError("You cannot edit a review at this time.")
    rating, text = _validate_review_content(rating, text)
    with transaction.atomic():
        review = (
            Review.objects.select_for_update()
            .select_related("tutor")
            .filter(pk=review_id, reviewer=reviewer)
            .first()
        )
        if review is None:
            raise ReviewActionError("You cannot edit this review.")
        if not may_review_tutor(reviewer, review.tutor):
            raise ReviewActionError(
                "You no longer have access to review this tutor."
            )
        review.rating = rating
        review.text = text
        review.edited_at = timezone.now()
        review.save(
            update_fields=("rating", "text", "edited_at", "updated_at"),
        )
        return review


def delete_review(*, review_id, reviewer):
    with transaction.atomic():
        review = (
            Review.objects.select_for_update()
            .filter(pk=review_id, reviewer=reviewer)
            .first()
        )
        if review is None:
            raise ReviewActionError("You cannot delete this review.")
        review.delete()


def consume_submission_rate_limit(*, scope, key, limit, now=None):
    now = now or timezone.now()
    bucket_start = now.replace(minute=0, second=0, microsecond=0)
    SubmissionRateLimit.objects.filter(
        bucket_start__lt=now - timedelta(days=1),
    ).delete()
    digest = hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        f"{scope}:{key}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    bucket, _ = SubmissionRateLimit.objects.get_or_create(
        scope=scope,
        key_hash=digest,
        bucket_start=bucket_start,
    )
    SubmissionRateLimit.objects.filter(pk=bucket.pk).update(count=F("count") + 1)
    bucket.refresh_from_db(fields=("count",))
    return bucket.count <= limit


def _can_post(user):
    return (
        user.is_authenticated
        and user.is_active
        and not user.is_suspended
        and can_interact(user)
    )


def question_visible_to_user(question, user):
    if (
        not question.hidden
        and question.answer
        and question.answered_at
        and TutorProfile.objects.publicly_visible()
        .filter(pk=question.tutor_id)
        .exists()
    ):
        return True
    return bool(
        user.is_authenticated
        and (
            question.asker_id == user.pk
            or question.tutor.user_id == user.pk
            or (user.is_active and user.is_staff)
        )
    )


def review_is_public(review):
    return (
        not review.hidden
        and review.reviewer_id is not None
        and review.reviewer.is_active
        and not review.reviewer.is_suspended
        and TutorProfile.objects.publicly_visible()
        .filter(pk=review.tutor_id)
        .exists()
    )


def comment_target_is_public(comment):
    if comment.question_id:
        return (
            not comment.question.hidden
            and bool(comment.question.answer)
            and comment.question.answered_at is not None
            and TutorProfile.objects.publicly_visible()
            .filter(pk=comment.question.tutor_id)
            .exists()
        )
    return review_is_public(comment.review)


def comment_visible_to_user(comment, user):
    if comment.question_id:
        owner_ids = (
            comment.question.asker_id,
            comment.question.tutor.user_id,
        )
    else:
        owner_ids = (
            comment.review.reviewer_id,
            comment.review.tutor.user_id,
        )
    if comment_target_is_public(comment) and not comment.hidden:
        return True
    return bool(
        user.is_authenticated
        and (
            comment.author_id == user.pk
            or user.pk in owner_ids
            or (user.is_active and user.is_staff)
        )
    )


def comment_can_be_reported(comment, user):
    return not comment.deleted and comment_visible_to_user(comment, user)


def create_tutor_question(*, tutor_id, asker, subject, question):
    if not _can_post(asker):
        raise TutorQuestionError("You cannot post a question at this time.")
    if subject is None or not Subject.objects.filter(pk=subject.pk, active=True).exists():
        raise TutorQuestionError("Choose an active subject.")
    if asker.role == User.Role.TUTOR and asker.tutor_profile.pk == tutor_id:
        raise TutorQuestionError("You cannot ask a question on your own profile.")
    question = (question or "").strip()
    if not question or len(question) > 3000:
        raise TutorQuestionError("Enter a question of up to 3000 characters.")
    try:
        validate_public_tutor_text(question)
    except ValidationError as error:
        raise TutorQuestionError(
            "Do not include personal information, email addresses, phone numbers or links."
        ) from error

    with transaction.atomic():
        tutor = (
            TutorProfile.objects.select_for_update()
            .filter(pk=tutor_id)
            .first()
        )
        if (
            tutor is None
            or not TutorProfile.objects.publicly_visible().filter(pk=tutor_id).exists()
        ):
            raise TutorQuestionError("This tutor profile is not available.")
        if not consume_submission_rate_limit(
            scope="tutor_question_user",
            key=str(asker.pk),
            limit=QUESTION_LIMIT_PER_HOUR,
        ):
            raise TutorQuestionError(
                "You have reached the question limit. Please try again later."
            )
        return TutorQuestion.objects.create(
            tutor=tutor,
            asker=asker,
            subject=subject,
            question=question,
        )


def create_comment(
    *,
    author,
    body,
    parent_id=None,
    question_id=None,
    review_id=None,
):
    if not _can_post(author):
        raise TutorQuestionError("You cannot post a comment at this time.")
    if (question_id is None) == (review_id is None):
        raise TutorQuestionError("Choose one item to comment on.")
    body = (body or "").strip()
    if not body or len(body) > 2000:
        raise TutorQuestionError("Enter a comment of up to 2000 characters.")
    if parent_id is not None:
        try:
            parent_id = int(parent_id)
        except (TypeError, ValueError) as error:
            raise TutorQuestionError("Choose a valid comment to reply to.") from error
    try:
        validate_public_tutor_text(body)
    except ValidationError as error:
        raise TutorQuestionError(
            "Do not include personal information, email addresses, phone numbers or links."
        ) from error

    with transaction.atomic():
        question = None
        review = None
        if question_id is not None:
            question = (
                TutorQuestion.objects.select_for_update()
                .filter(
                    pk=question_id,
                    hidden=False,
                    answer__gt="",
                    answered_at__isnull=False,
                    tutor__in=TutorProfile.objects.publicly_visible().values("pk"),
                )
                .first()
            )
            if question is None:
                raise TutorQuestionError(
                    "Comments are only available on public answers."
                )
        else:
            review = (
                Review.objects.select_for_update()
                .filter(
                    pk=review_id,
                    hidden=False,
                    reviewer__is_active=True,
                    reviewer__is_suspended=False,
                    tutor__in=TutorProfile.objects.publicly_visible().values("pk"),
                )
                .first()
            )
            if review is None:
                raise TutorQuestionError(
                    "Comments are only available on public reviews."
                )
        parent = None
        if parent_id is not None:
            parent_target = (
                {"question": question, "review__isnull": True}
                if question is not None
                else {"review": review, "question__isnull": True}
            )
            parent = (
                CommunityComment.objects.select_for_update()
                .filter(
                    pk=parent_id,
                    parent__isnull=True,
                    hidden=False,
                    deleted=False,
                    **parent_target,
                )
                .first()
            )
            if parent is None:
                raise TutorQuestionError(
                    "Replies must be attached to a visible top-level comment."
                )
        return CommunityComment.objects.create(
            question=question,
            review=review,
            author=author,
            parent=parent,
            body=body,
        )


class CommentActionError(Exception):
    pass


def delete_comment(*, comment_id, author):
    with transaction.atomic():
        comment = (
            CommunityComment.objects.select_for_update()
            .filter(pk=comment_id, author=author)
            .first()
        )
        if comment is None:
            raise CommentActionError("Comment not found.")
        comment.reactions.all().delete()
        if comment.replies.exists():
            comment.body = ""
            comment.author = None
            comment.deleted = True
            comment.save(
                update_fields=("body", "author", "deleted", "updated_at")
            )
        else:
            comment.delete()
        return comment


class ReactionError(Exception):
    pass


def _reaction_target_is_public(target):
    if isinstance(target, TutorQuestion):
        return (
            not target.hidden
            and bool(target.answer)
            and target.answered_at is not None
            and TutorProfile.objects.publicly_visible()
            .filter(pk=target.tutor_id)
            .exists()
        )
    if isinstance(target, Review):
        return review_is_public(target)
    if isinstance(target, CommunityComment):
        return (
            not target.hidden
            and not target.deleted
            and comment_target_is_public(target)
        )
    return False


def toggle_reaction(*, user, target, reaction_kind):
    if not _can_post(user):
        raise ReactionError("You cannot react at this time.")
    if reaction_kind not in Reaction.Kind.values:
        raise ReactionError("Choose a valid reaction.")

    with transaction.atomic():
        if isinstance(target, TutorQuestion):
            target = (
                TutorQuestion.objects.select_for_update()
                .select_related("tutor__user")
                .filter(pk=target.pk)
                .first()
            )
        elif isinstance(target, Review):
            target = (
                Review.objects.select_for_update()
                .select_related("tutor__user", "reviewer")
                .filter(pk=target.pk)
                .first()
            )
        elif isinstance(target, CommunityComment):
            target = (
                CommunityComment.objects.select_for_update()
                .select_related(
                    "question__tutor__user",
                    "question__asker",
                    "review__tutor__user",
                    "review__reviewer",
                )
                .filter(pk=target.pk)
                .first()
            )
        else:
            raise ReactionError("This content does not support reactions.")
        if target is None or not _reaction_target_is_public(target):
            raise ReactionError("Reactions are only available on public content.")

        content_type = ContentType.objects.get_for_model(target)
        existing = (
            Reaction.objects.select_for_update()
            .filter(
                user=user,
                target_content_type=content_type,
                target_object_id=target.pk,
            )
            .first()
        )
        if existing is not None:
            if existing.reaction == reaction_kind:
                existing.delete()
                return None
            existing.reaction = reaction_kind
            existing.save(update_fields=("reaction", "updated_at"))
            return existing
        reaction, created = Reaction.objects.get_or_create(
            user=user,
            target_content_type=content_type,
            target_object_id=target.pk,
            defaults={"reaction": reaction_kind},
        )
        if created:
            return reaction
        if reaction.reaction == reaction_kind:
            reaction.delete()
            return None
        reaction.reaction = reaction_kind
        reaction.save(update_fields=("reaction", "updated_at"))
        return reaction


def answer_tutor_question(*, question_id, tutor_user, answer):
    if (
        not _can_post(tutor_user)
        or tutor_user.role != User.Role.TUTOR
    ):
        raise TutorQuestionError("You cannot answer questions at this time.")
    answer = (answer or "").strip()
    if len(answer) > 3000:
        raise TutorQuestionError("Answers cannot exceed 3000 characters.")
    try:
        validate_public_tutor_text(answer)
    except ValidationError as error:
        raise TutorQuestionError(
            "Do not include email addresses, phone numbers or links."
        ) from error

    with transaction.atomic():
        question = (
            TutorQuestion.objects.select_for_update()
            .filter(pk=question_id, tutor__user=tutor_user)
            .first()
        )
        if question is None:
            raise TutorQuestionError("Question not found.")
        was_answered = bool(question.answer)
        if answer and not was_answered:
            question.answered_at = timezone.now()
        elif not answer:
            question.answered_at = None
        question.answer = answer
        question.save(update_fields=("answer", "answered_at", "updated_at"))
        if answer and not was_answered and question.asker_id:
            from notifications.models import Notification
            from notifications.services import notify_users, student_event_recipients

            notify_users(
                recipients=student_event_recipients(question.asker),
                notification_type=Notification.Type.QUESTION_ANSWERED,
                safe_link=reverse(
                    "community:tutor_questions",
                    kwargs={"public_id": question.tutor.public_id},
                ),
                dedupe_key=f"tutor-question:{question.pk}:answered",
            )
        return question


def submit_contact_enquiry(*, name, email, subject, message):
    recipients = list(
        User.objects.filter(is_active=True, is_staff=True)
        .exclude(email="")
        .order_by("pk")
    )
    if not recipients:
        raise ContactSubmissionError(
            "Contact enquiries cannot be delivered because no staff recipients are configured."
        )

    enquiry = ContactEnquiry.objects.create(
        name=name.strip(),
        email=email.strip().lower(),
        subject=subject.strip(),
        message=message.strip(),
    )
    from notifications.models import Notification
    from notifications.services import notify_users

    notify_users(
        recipients=recipients,
        notification_type=Notification.Type.CONTACT_ENQUIRY,
        safe_link=reverse("admin:community_contactenquiry_changelist"),
        dedupe_key=f"contact-enquiry:{enquiry.pk}",
    )
    return enquiry


def report_target_is_allowed(reporter, target):
    if isinstance(target, TutorProfile):
        return TutorProfile.objects.publicly_visible().filter(pk=target.pk).exists()
    if isinstance(target, Review):
        return (
            not target.hidden
            and target.reviewer_id is not None
            and target.reviewer_id != reporter.pk
            and target.reviewer.is_active
            and not target.reviewer.is_suspended
            and TutorProfile.objects.publicly_visible()
            .filter(pk=target.tutor_id)
            .exists()
        ) or bool(
            reporter.is_authenticated
            and (
                target.reviewer_id == reporter.pk
                or (reporter.is_active and reporter.is_staff)
            )
        )
    if isinstance(target, TutorQuestion):
        return question_visible_to_user(target, reporter)
    if isinstance(target, CommunityComment):
        return comment_can_be_reported(target, reporter)
    if isinstance(target, Message):
        return (
            not target.removed
            and conversation_visible_to_user(target.conversation, reporter)
        )
    if not isinstance(target, User) or target.pk == reporter.pk:
        return False
    reporter_shared = (
        Q(tutor__user=reporter)
        | Q(student=reporter)
        | Q(booked_by=reporter)
    )
    target_shared = (
        Q(tutor__user=target)
        | Q(student=target)
        | Q(booked_by=target)
    )
    if Lesson.objects.filter(reporter_shared & target_shared).exists():
        return True
    return (
        reporter.role == User.Role.PARENT
        and Lesson.objects.filter(
            student__in=get_approved_children(reporter),
        )
        .filter(target_shared)
        .exists()
    )


def submit_report(*, reporter, target, category, details):
    if not reporter.is_authenticated or not reporter.is_active:
        raise ReportSubmissionError("You must be signed in to submit a report.")
    if category not in Report.Category.values:
        raise ReportSubmissionError("Choose a valid report category.")
    details = (details or "").strip()
    if not details:
        raise ReportSubmissionError("Report details are required.")
    if len(details) > 3000:
        raise ReportSubmissionError("Report details cannot exceed 3000 characters.")
    if not report_target_is_allowed(reporter, target):
        raise ReportSubmissionError("You cannot report this person or profile.")

    now = timezone.now()
    try:
        with transaction.atomic():
            locked_reporter = User.objects.select_for_update().get(pk=reporter.pk)
            recent_count = Report.objects.filter(
                reporter=locked_reporter,
                created_at__gte=now - REPORT_WINDOW,
            ).count()
            if recent_count >= REPORT_LIMIT_PER_HOUR:
                raise ReportSubmissionError(
                    "You have reached the report limit. Please try again later."
                )

            report = Report.objects.create(
                reporter=locked_reporter,
                target_content_type=ContentType.objects.get_for_model(target),
                target_object_id=target.pk,
                category=category,
                details=details,
            )
            if category == Report.Category.SAFEGUARDING:
                recipients = list(
                    User.objects.filter(is_active=True, is_staff=True)
                    .exclude(email="")
                    .order_by("pk")
                )
                if not recipients:
                    raise ReportSubmissionError(
                        "No staff notification recipients are configured."
                    )
                from notifications.models import Notification
                from notifications.services import notify_users

                notify_users(
                    recipients=recipients,
                    notification_type=Notification.Type.SAFEGUARDING_REPORT,
                    safe_link=reverse("community:staff_reports"),
                    dedupe_key=f"safeguarding-report:{report.pk}",
                )
    except User.DoesNotExist as error:
        raise ReportSubmissionError(
            "You must be signed in to submit a report."
        ) from error
    return report


def staff_report_queryset():
    return (
        Report.objects.select_related(
            "reporter",
            "handled_by",
            "target_content_type",
        )
        .prefetch_related("target")
        .annotate(
            safeguarding_priority=Case(
                When(category=Report.Category.SAFEGUARDING, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            ),
        )
        .order_by("safeguarding_priority", "created_at", "pk")
    )


def _require_moderation_permission(actor, permission):
    if (
        not actor.is_authenticated
        or not actor.is_active
        or not actor.is_staff
        or not actor.has_perm(permission)
    ):
        raise ModerationActionError("You do not have permission to moderate.")


def _clean_reason(reason):
    reason = (reason or "").strip()
    if not reason:
        raise ModerationActionError("A reason is required.")
    if len(reason) > 1000:
        raise ModerationActionError("The reason cannot exceed 1000 characters.")
    return reason


def hide_tutor_profile(*, profile_id, actor, reason):
    _require_moderation_permission(actor, "community.moderate_accounts")
    reason = _clean_reason(reason)
    with transaction.atomic():
        profile = (
            TutorProfile.objects.select_for_update()
            .filter(pk=profile_id)
            .first()
        )
        if profile is None:
            raise ModerationActionError("Tutor profile not found.")
        if profile.is_hidden:
            return profile
        profile.is_hidden = True
        profile.is_published = False
        profile.save(update_fields=("is_hidden", "is_published", "updated_at"))
        ModerationAuditEntry.objects.create(
            actor=actor,
            target_content_type=ContentType.objects.get_for_model(profile),
            target_object_id=profile.pk,
            action=ModerationAuditEntry.Action.PROFILE_HIDDEN,
            reason=reason,
        )
        return profile


def suspend_account(*, user_id, actor, reason):
    _require_moderation_permission(actor, "community.moderate_accounts")
    reason = _clean_reason(reason)
    with transaction.atomic():
        target_user = (
            User.objects.select_for_update()
            .filter(pk=user_id)
            .first()
        )
        if target_user is None:
            raise ModerationActionError("Account not found.")
        if target_user.is_suspended:
            return target_user
        was_active = target_user.is_active
        target_user.is_suspended = True
        target_user.is_active = False
        target_user.save(update_fields=("is_suspended", "is_active", "updated_at"))
        ModerationAuditEntry.objects.create(
            actor=actor,
            target_content_type=ContentType.objects.get_for_model(target_user),
            target_object_id=target_user.pk,
            action=ModerationAuditEntry.Action.ACCOUNT_SUSPENDED,
            reason=reason,
            was_active=was_active,
        )
        from bookings.services import cancel_future_lessons_for_user

        cancel_future_lessons_for_user(target_user)
        return target_user


def restore_account(*, user_id, actor, reason):
    _require_moderation_permission(actor, "community.moderate_accounts")
    reason = _clean_reason(reason)
    with transaction.atomic():
        target_user = (
            User.objects.select_for_update()
            .filter(pk=user_id)
            .first()
        )
        if target_user is None:
            raise ModerationActionError("Account not found.")
        if not target_user.is_suspended:
            return target_user
        previous_suspension = (
            ModerationAuditEntry.objects.filter(
                target_content_type=ContentType.objects.get_for_model(target_user),
                target_object_id=target_user.pk,
                action=ModerationAuditEntry.Action.ACCOUNT_SUSPENDED,
            )
            .order_by("-created_at", "-pk")
            .first()
        )
        was_active = (
            previous_suspension.was_active
            if previous_suspension is not None
            else False
        )
        target_user.is_suspended = False
        target_user.is_active = was_active
        target_user.save(update_fields=("is_suspended", "is_active", "updated_at"))
        ModerationAuditEntry.objects.create(
            actor=actor,
            target_content_type=ContentType.objects.get_for_model(target_user),
            target_object_id=target_user.pk,
            action=ModerationAuditEntry.Action.ACCOUNT_RESTORED,
            reason=reason,
            was_active=was_active,
        )
        return target_user
