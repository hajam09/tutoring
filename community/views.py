from django.contrib import messages
from django.contrib.auth.decorators import login_not_required, login_required
from django.contrib.auth.views import redirect_to_login
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods
from django.views.decorators.http import require_POST

from accounts.permissions import (
    InteractionPermissionDenied,
    can_interact,
    interaction_required,
)
from accounts.models import User
from accounts.services import get_approved_children
from tutors.models import TutorProfile

from .forms import (
    CommentForm,
    ContactEnquiryForm,
    MessageForm,
    ModerationActionForm,
    ReportForm,
    ReviewForm,
    TutorAnswerForm,
    TutorQuestionForm,
)
from .services import (
    CONTACT_LIMIT_PER_HOUR,
    ContactSubmissionError,
    CommentActionError,
    MessagingError,
    ModerationActionError,
    ReactionError,
    ReportSubmissionError,
    ReviewActionError,
    TutorQuestionError,
    answer_tutor_question,
    consume_submission_rate_limit,
    conversation_visible_to_user,
    comment_can_be_reported,
    create_comment,
    create_review,
    create_tutor_question,
    delete_review,
    delete_comment,
    edit_review,
    get_or_create_conversation,
    hide_tutor_profile,
    may_review_tutor,
    question_visible_to_user,
    report_target_is_allowed,
    restore_account,
    staff_report_queryset,
    send_message,
    submit_contact_enquiry,
    submit_report,
    suspend_account,
    toggle_reaction,
    tutor_can_start_conversation,
)
from .models import (
    CommunityComment,
    Conversation,
    Message,
    Reaction,
    Report,
    Review,
    StaffConversationAccessAudit,
    TutorQuestion,
)


def _require_staff_permission(user, permission):
    if (
        not user.is_active
        or not user.is_staff
        or not user.has_perm(permission)
    ):
        raise PermissionDenied


@login_not_required
@require_http_methods(["GET", "POST"])
def contact_us(request):
    form = ContactEnquiryForm(request.POST if request.method == "POST" else None)
    if request.method == "POST":
        remote_address = request.META.get("REMOTE_ADDR") or "unknown"
        if not consume_submission_rate_limit(
            scope="contact_ip",
            key=remote_address,
            limit=CONTACT_LIMIT_PER_HOUR,
        ):
            form.add_error(
                None,
                "Too many contact submissions. Please try again later.",
            )
            return render(
                request,
                "community/contact_us.html",
                {"form": form},
                status=429,
            )
        if (request.POST.get("website") or "").strip():
            return render(request, "community/contact_submitted.html")
        if form.is_valid():
            try:
                submit_contact_enquiry(
                    name=form.cleaned_data["name"],
                    email=form.cleaned_data["email"],
                    subject=form.cleaned_data["subject"],
                    message=form.cleaned_data["message"],
                )
            except ContactSubmissionError as error:
                form.add_error(None, str(error))
            else:
                return render(request, "community/contact_submitted.html")
    return render(request, "community/contact_us.html", {"form": form})


@login_not_required
@require_http_methods(["GET", "POST"])
def tutor_questions(request, public_id):
    profile = get_object_or_404(
        TutorProfile.objects.publicly_visible().select_related("user"),
        public_id=public_id,
    )
    if request.method == "POST":
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if (
            not request.user.is_active
            or request.user.is_suspended
            or not can_interact(request.user)
        ):
            raise InteractionPermissionDenied

        action = request.POST.get("action")
        if action == "ask":
            form = TutorQuestionForm(request.POST)
            if form.is_valid():
                try:
                    create_tutor_question(
                        tutor_id=profile.pk,
                        asker=request.user,
                        subject=form.cleaned_data["subject"],
                        question=form.cleaned_data["question"],
                    )
                except TutorQuestionError as error:
                    form.add_error(None, str(error))
                else:
                    messages.success(request, "Your question has been submitted.")
                    return redirect("community:tutor_questions", public_id=public_id)
            return _render_tutor_questions(request, profile, question_form=form)
        if action == "answer":
            question = get_object_or_404(
                TutorQuestion,
                pk=_posted_integer(request, "question_id"),
                tutor=profile,
            )
            form = TutorAnswerForm(request.POST)
            if form.is_valid():
                try:
                    answer_tutor_question(
                        question_id=question.pk,
                        tutor_user=request.user,
                        answer=form.cleaned_data["answer"],
                    )
                except TutorQuestionError as error:
                    form.add_error(None, str(error))
                else:
                    messages.success(request, "Your answer has been saved.")
                    return redirect("community:tutor_questions", public_id=public_id)
            return _render_tutor_questions(
                request,
                profile,
                question_form=TutorQuestionForm(),
                answer_error_question_id=question.pk,
                answer_form=form,
            )
        if action == "comment":
            question_id = _posted_integer(request, "question_id")
            question = get_object_or_404(
                TutorQuestion.objects.filter(
                    tutor=profile,
                    hidden=False,
                    answer__gt="",
                    answered_at__isnull=False,
                ),
                pk=question_id,
            )
            raw_parent_id = request.POST.get("parent_id", "").strip()
            try:
                parent_id = int(raw_parent_id) if raw_parent_id else None
            except ValueError:
                parent_id = -1
            form = CommentForm(request.POST)
            if form.is_valid():
                try:
                    create_comment(
                        question_id=question.pk,
                        author=request.user,
                        body=form.cleaned_data["body"],
                        parent_id=parent_id,
                    )
                except TutorQuestionError as error:
                    form.add_error(None, str(error))
                else:
                    messages.success(request, "Your comment has been posted.")
                    return redirect("community:tutor_questions", public_id=public_id)
            return _render_tutor_questions(
                request,
                profile,
                comment_form=form,
                comment_error_question_id=question.pk,
                comment_error_parent_id=parent_id,
            )
        raise PermissionDenied

    return _render_tutor_questions(request, profile)


def _posted_integer(request, field_name):
    try:
        return int(request.POST.get(field_name, ""))
    except (TypeError, ValueError) as error:
        raise Http404 from error


def _render_tutor_questions(
    request,
    profile,
    *,
    question_form=None,
    answer_error_question_id=None,
    answer_form=None,
    comment_form=None,
    comment_error_question_id=None,
    comment_error_parent_id=None,
):
    public_questions = Q(
        hidden=False,
        answer__gt="",
        answered_at__isnull=False,
    )
    questions = TutorQuestion.objects.filter(tutor=profile).filter(public_questions)
    if request.user.is_authenticated:
        private_questions = Q(asker=request.user) | Q(tutor__user=request.user)
        if request.user.is_active and request.user.is_staff:
            questions = TutorQuestion.objects.filter(tutor=profile)
        else:
            questions = TutorQuestion.objects.filter(tutor=profile).filter(
                public_questions | private_questions
            )
    questions = questions.select_related(
        "asker",
        "asker__student_profile",
        "subject",
        "tutor__user",
    ).annotate(
        like_count=Count(
            "reactions",
            filter=Q(reactions__reaction=Reaction.Kind.LIKE),
        ),
        dislike_count=Count(
            "reactions",
            filter=Q(reactions__reaction=Reaction.Kind.DISLIKE),
        ),
    ).order_by("-created_at", "-pk")
    viewer_reactions = (
        Reaction.objects.filter(user_id=request.user.pk)
        if request.user.is_authenticated
        else Reaction.objects.none()
    )
    comment_visibility = Q(hidden=False)
    if request.user.is_authenticated:
        if request.user.is_active and request.user.is_staff:
            comment_visibility = Q()
        else:
            comment_visibility |= (
                Q(author=request.user)
                | Q(question__asker=request.user)
                | Q(question__tutor__user=request.user)
            )
    visible_comments = (
        CommunityComment.objects.filter(comment_visibility)
        .select_related(
            "author",
            "author__student_profile",
            "parent",
            "parent__author",
            "parent__author__student_profile",
            "review__tutor__user",
            "review__reviewer",
        )
        .annotate(
            like_count=Count(
                "reactions",
                filter=Q(reactions__reaction=Reaction.Kind.LIKE),
            ),
            dislike_count=Count(
                "reactions",
                filter=Q(reactions__reaction=Reaction.Kind.DISLIKE),
            ),
        )
        .prefetch_related(
            Prefetch(
                "reactions",
                queryset=viewer_reactions,
                to_attr="viewer_reactions",
            )
        )
    )
    questions = questions.prefetch_related(
        Prefetch(
            "reactions",
            queryset=viewer_reactions,
            to_attr="viewer_reactions",
        ),
        Prefetch(
            "comments",
            queryset=visible_comments,
            to_attr="visible_comments",
        ),
    )
    page = Paginator(questions, 20).get_page(request.GET.get("page"))
    can_post = (
        request.user.is_authenticated
        and request.user.is_active
        and not request.user.is_suspended
        and can_interact(request.user)
    )
    can_ask = can_post and request.user.pk != profile.user_id
    can_answer = (
        request.user.is_authenticated
        and request.user.is_active
        and not request.user.is_suspended
        and request.user.pk == profile.user_id
    )
    for question in page.object_list:
        question.viewer_reaction = next(
            iter(question.viewer_reactions),
            None,
        )
        for comment in question.visible_comments:
            comment.viewer_reaction = next(
                iter(comment.viewer_reactions),
                None,
            )
    return render(
        request,
        "community/tutor_questions.html",
        {
            "profile": profile,
            "questions": page,
            "question_form": question_form or TutorQuestionForm(),
            "can_ask": can_ask,
            "can_answer": can_answer,
            "can_comment": can_post,
            "can_react": can_post,
            "answer_error_question_id": answer_error_question_id,
            "answer_form": answer_form or TutorAnswerForm(),
            "comment_form": comment_form or CommentForm(),
            "comment_error_question_id": comment_error_question_id,
            "comment_error_parent_id": comment_error_parent_id,
        },
    )


@login_required
@require_POST
def submit_review_view(request, public_id):
    profile = get_object_or_404(
        TutorProfile.objects.publicly_visible(),
        public_id=public_id,
    )
    if (
        not request.user.is_active
        or request.user.is_suspended
        or not can_interact(request.user)
    ):
        raise InteractionPermissionDenied

    form = ReviewForm(request.POST)
    if form.is_valid():
        try:
            create_review(
                tutor_id=profile.pk,
                reviewer=request.user,
                rating=form.cleaned_data["rating"],
                text=form.cleaned_data["text"],
            )
        except ReviewActionError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, "Your review has been submitted.")
    else:
        messages.error(
            request,
            " ".join(
                message
                for messages_for_field in form.errors.values()
                for message in messages_for_field
            ),
        )
    return _safe_redirect(
        request,
        redirect("tutors:public_profile", public_id=profile.public_id).url,
    )


@login_required
@require_POST
def edit_review_view(request, review_id):
    review = get_object_or_404(
        Review.objects.select_related("tutor"),
        pk=review_id,
        reviewer=request.user,
    )
    if (
        not request.user.is_active
        or request.user.is_suspended
        or not can_interact(request.user)
    ):
        raise InteractionPermissionDenied

    form = ReviewForm(request.POST)
    if form.is_valid():
        try:
            edit_review(
                review_id=review.pk,
                reviewer=request.user,
                rating=form.cleaned_data["rating"],
                text=form.cleaned_data["text"],
            )
        except ReviewActionError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, "Your review has been updated.")
    else:
        messages.error(
            request,
            " ".join(
                message
                for messages_for_field in form.errors.values()
                for message in messages_for_field
            ),
        )
    return _safe_redirect(
        request,
        redirect(
            "tutors:public_profile",
            public_id=review.tutor.public_id,
        ).url,
    )


@login_required
@require_POST
def delete_review_view(request, review_id):
    review = get_object_or_404(
        Review.objects.select_related("tutor"),
        pk=review_id,
        reviewer=request.user,
    )
    try:
        delete_review(review_id=review.pk, reviewer=request.user)
    except ReviewActionError as error:
        raise Http404 from error
    messages.success(request, "Your review has been deleted.")
    return _safe_redirect(
        request,
        redirect(
            "tutors:public_profile",
            public_id=review.tutor.public_id,
        ).url,
    )


@login_required
@require_POST
def add_review_comment_view(request, review_id):
    if (
        not request.user.is_active
        or request.user.is_suspended
        or not can_interact(request.user)
    ):
        raise InteractionPermissionDenied
    review = get_object_or_404(
        Review.objects.select_related("tutor"),
        pk=review_id,
        hidden=False,
        reviewer__is_active=True,
        reviewer__is_suspended=False,
        tutor__in=TutorProfile.objects.publicly_visible().values("pk"),
    )
    raw_parent_id = request.POST.get("parent_id", "").strip()
    try:
        parent_id = int(raw_parent_id) if raw_parent_id else None
    except (TypeError, ValueError):
        parent_id = -1
    form = CommentForm(request.POST)
    if form.is_valid():
        try:
            create_comment(
                review_id=review.pk,
                author=request.user,
                body=form.cleaned_data["body"],
                parent_id=parent_id,
            )
        except TutorQuestionError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, "Your comment has been posted.")
    else:
        messages.error(
            request,
            " ".join(
                message
                for messages_for_field in form.errors.values()
                for message in messages_for_field
            ),
        )
    return _safe_redirect(
        request,
        redirect(
            "tutors:public_profile",
            public_id=review.tutor.public_id,
        ).url,
    )


@login_required
def report_question(request, question_id):
    question = get_object_or_404(
        TutorQuestion.objects.select_related("tutor__user", "asker"),
        pk=question_id,
    )
    if not question_visible_to_user(question, request.user):
        raise Http404
    form = ReportForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            submit_report(
                reporter=request.user,
                target=question,
                category=form.cleaned_data["category"],
                details=form.cleaned_data["details"],
            )
        except ReportSubmissionError as error:
            form.add_error(None, str(error))
        else:
            return render(request, "community/report_submitted.html")
    return render(
        request,
        "community/report_form.html",
        {
            "form": form,
            "target_name": question.tutor.user.public_name,
        },
    )


@login_required
def report_review(request, review_id):
    review = get_object_or_404(
        Review.objects.select_related("tutor__user", "reviewer"),
        pk=review_id,
    )
    if not report_target_is_allowed(request.user, review):
        raise Http404
    form = ReportForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            submit_report(
                reporter=request.user,
                target=review,
                category=form.cleaned_data["category"],
                details=form.cleaned_data["details"],
            )
        except ReportSubmissionError as error:
            form.add_error(None, str(error))
        else:
            return render(request, "community/report_submitted.html")
    return render(
        request,
        "community/report_form.html",
        {"form": form, "target_name": review.tutor.user.public_name},
    )


@login_required
def report_comment(request, comment_id):
    comment = get_object_or_404(
        CommunityComment.objects.select_related(
            "question__tutor__user",
            "question__asker",
            "review__tutor__user",
            "review__reviewer",
            "author",
        ),
        pk=comment_id,
    )
    if not comment_can_be_reported(comment, request.user):
        raise Http404
    form = ReportForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            submit_report(
                reporter=request.user,
                target=comment,
                category=form.cleaned_data["category"],
                details=form.cleaned_data["details"],
            )
        except ReportSubmissionError as error:
            form.add_error(None, str(error))
        else:
            return render(request, "community/report_submitted.html")
    return render(
        request,
        "community/report_form.html",
        {
            "form": form,
            "target_name": (
                comment.author.public_name
                if comment.author_id
                else "comment"
            ),
        },
    )


def _safe_redirect(request, fallback_url):
    next_url = request.POST.get("next", "")
    if url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect(fallback_url)


@login_required
@require_POST
def delete_comment_view(request, comment_id):
    comment = get_object_or_404(
        CommunityComment.objects.select_related(
            "question__tutor",
            "review__tutor",
        ),
        pk=comment_id,
        author=request.user,
    )
    fallback_url = redirect(
        (
            "community:tutor_questions"
            if comment.question_id
            else "tutors:public_profile"
        ),
        public_id=comment.tutor_profile.public_id,
    ).url
    try:
        delete_comment(comment_id=comment.pk, author=request.user)
    except CommentActionError as error:
        raise Http404 from error
    return _safe_redirect(request, fallback_url)


@require_POST
@interaction_required
def toggle_reaction_view(request, target_type, target_id):
    if not request.user.is_active or request.user.is_suspended:
        raise PermissionDenied
    if target_type == "question":
        target = get_object_or_404(
            TutorQuestion.objects.select_related("tutor"),
            pk=target_id,
        )
        tutor = target.tutor
        fallback_name = "community:tutor_questions"
    elif target_type == "review":
        target = get_object_or_404(
            Review.objects.select_related("tutor"),
            pk=target_id,
        )
        tutor = target.tutor
        fallback_name = "tutors:public_profile"
    elif target_type == "comment":
        target = get_object_or_404(
            CommunityComment.objects.select_related(
                "question__tutor",
                "review__tutor",
            ),
            pk=target_id,
        )
        tutor = target.tutor_profile
        fallback_name = (
            "community:tutor_questions"
            if target.question_id
            else "tutors:public_profile"
        )
    else:
        raise Http404

    fallback_url = redirect(
        fallback_name,
        public_id=tutor.public_id,
    ).url
    try:
        toggle_reaction(
            user=request.user,
            target=target,
            reaction_kind=request.POST.get("reaction"),
        )
    except ReactionError as error:
        raise Http404 from error
    return _safe_redirect(request, fallback_url)


@login_required
def report_tutor(request, public_id):
    tutor = get_object_or_404(
        TutorProfile.objects.publicly_visible().select_related("user"),
        public_id=public_id,
    )
    if tutor.user_id == request.user.pk:
        raise PermissionDenied
    form = ReportForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            submit_report(
                reporter=request.user,
                target=tutor,
                category=form.cleaned_data["category"],
                details=form.cleaned_data["details"],
            )
        except ReportSubmissionError as error:
            form.add_error(None, str(error))
        else:
            return render(request, "community/report_submitted.html")
    return render(
        request,
        "community/report_form.html",
        {"form": form, "target_name": tutor.user.get_full_name()},
    )


@login_required
def report_person(request, user_id):
    target_user = get_object_or_404(User, pk=user_id)
    if (
        target_user.pk == request.user.pk
        or not report_target_is_allowed(request.user, target_user)
    ):
        raise PermissionDenied
    form = ReportForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            submit_report(
                reporter=request.user,
                target=target_user,
                category=form.cleaned_data["category"],
                details=form.cleaned_data["details"],
            )
        except ReportSubmissionError as error:
            form.add_error(None, str(error))
        else:
            return render(request, "community/report_submitted.html")
    return render(
        request,
        "community/report_form.html",
        {"form": form, "target_name": target_user.get_full_name()},
    )


@login_required
def messages_list(request):
    if (
        not request.user.is_active
        or request.user.is_suspended
        or not can_interact(request.user)
    ):
        raise Http404

    conversations = Conversation.objects.select_related(
        "tutor__user",
        "student__student_profile",
    )
    if request.user.role == User.Role.TUTOR:
        conversations = conversations.filter(tutor__user=request.user)
    elif request.user.role == User.Role.STUDENT:
        conversations = conversations.filter(student=request.user)
    elif request.user.role == User.Role.PARENT:
        conversations = conversations.filter(
            student__in=get_approved_children(request.user),
        )
    else:
        conversations = conversations.none()
    conversations = conversations.prefetch_related(
        Prefetch(
            "messages",
            queryset=Message.objects.select_related("sender").order_by(
                "-created_at",
                "-pk",
            )[:1],
            to_attr="latest_messages",
        )
    )
    return render(
        request,
        "community/messages.html",
        {"conversations": conversations},
    )


def _render_conversation(request, conversation, *, staff_report=None, form=None):
    conversation_messages = (
        Message.objects.filter(conversation=conversation)
        .select_related("sender")
        .order_by("created_at", "pk")
    )
    response = render(
        request,
        "community/conversation.html",
        {
            "conversation": conversation,
            "conversation_messages": conversation_messages,
            "student_is_minor": conversation.student.student_profile.is_minor,
            "staff_report": staff_report,
            "can_send": staff_report is None,
            "form": form,
        },
    )
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_http_methods(["GET", "POST"])
def conversation_detail(request, conversation_id):
    conversation = get_object_or_404(
        Conversation.objects.select_related(
            "tutor__user",
            "student__student_profile",
        ),
        pk=conversation_id,
    )
    if not conversation_visible_to_user(conversation, request.user):
        raise Http404

    form = MessageForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            send_message(
                conversation_id=conversation.pk,
                sender=request.user,
                body=form.cleaned_data["body"],
            )
        except MessagingError as error:
            form.add_error(None, str(error))
        else:
            return redirect("community:conversation", conversation.pk)
    return _render_conversation(request, conversation, form=form)


@login_required
@require_http_methods(["GET", "POST"])
def start_tutor_conversation(request, public_id):
    tutor = get_object_or_404(
        TutorProfile.objects.publicly_visible().select_related("user"),
        public_id=public_id,
    )
    if request.user.role == User.Role.STUDENT:
        student = request.user
        children = None
    elif request.user.role == User.Role.PARENT:
        children = get_approved_children(request.user).order_by("first_name", "pk")
        student = None
        if not children.exists():
            raise Http404
    else:
        raise Http404
    if not request.user.is_active or request.user.is_suspended:
        raise Http404

    form = MessageForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and student is None:
        child_id = request.POST.get("student_id", "")
        if child_id.isdigit():
            student = children.filter(pk=int(child_id)).first()
        if student is None:
            form.add_error(None, "Choose a child you currently have access to.")
    if student is not None:
        existing = Conversation.objects.filter(
            tutor=tutor,
            student=student,
        ).first()
        if existing is not None:
            if conversation_visible_to_user(existing, request.user):
                return redirect("community:conversation", existing.pk)
            raise Http404
        if not can_interact(request.user):
            raise InteractionPermissionDenied
    if request.method == "POST" and form.is_valid() and student is not None:
        try:
            with transaction.atomic():
                conversation = get_or_create_conversation(
                    tutor=tutor,
                    student=student,
                    actor=request.user,
                )
                send_message(
                    conversation_id=conversation.pk,
                    sender=request.user,
                    body=form.cleaned_data["body"],
                )
        except MessagingError as error:
            form.add_error(None, str(error))
        else:
            return redirect("community:conversation", conversation.pk)

    response = render(
        request,
        "community/start_conversation.html",
        {
            "tutor": tutor,
            "student": student,
            "children": children,
            "form": form,
        },
    )
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_http_methods(["GET", "POST"])
def start_student_conversation(request, student_id):
    if request.user.role != User.Role.TUTOR:
        raise Http404
    if not request.user.is_active or request.user.is_suspended:
        raise Http404
    if not can_interact(request.user):
        raise InteractionPermissionDenied
    tutor = get_object_or_404(TutorProfile, user=request.user)
    student = get_object_or_404(
        User.objects.filter(role=User.Role.STUDENT).select_related(
            "student_profile",
        ),
        pk=student_id,
    )
    existing = Conversation.objects.filter(tutor=tutor, student=student).first()
    if existing is not None:
        if conversation_visible_to_user(existing, request.user):
            return redirect("community:conversation", existing.pk)
        raise Http404
    if not tutor_can_start_conversation(tutor, student):
        raise Http404

    form = MessageForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                conversation = get_or_create_conversation(
                    tutor=tutor,
                    student=student,
                    actor=request.user,
                )
                send_message(
                    conversation_id=conversation.pk,
                    sender=request.user,
                    body=form.cleaned_data["body"],
                )
        except MessagingError as error:
            form.add_error(None, str(error))
        else:
            return redirect("community:conversation", conversation.pk)

    response = render(
        request,
        "community/start_conversation.html",
        {"tutor": tutor, "student": student, "form": form},
    )
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_http_methods(["GET", "POST"])
def report_message(request, message_id):
    message = get_object_or_404(
        Message.objects.select_related(
            "sender",
            "conversation__tutor__user",
            "conversation__student__student_profile",
        ),
        pk=message_id,
        removed=False,
    )
    if not conversation_visible_to_user(message.conversation, request.user):
        raise Http404
    form = ReportForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            submit_report(
                reporter=request.user,
                target=message,
                category=form.cleaned_data["category"],
                details=form.cleaned_data["details"],
            )
        except ReportSubmissionError as error:
            form.add_error(None, str(error))
        else:
            return render(request, "community/report_submitted.html")
    return render(
        request,
        "community/report_form.html",
        {
            "form": form,
            "target_name": (
                message.sender.public_name
                if message.sender_id
                else "message"
            ),
        },
    )


@login_required
def reported_conversation(request, report_id):
    _require_staff_permission(request.user, "community.review_reports")
    message_type = ContentType.objects.get_for_model(Message)
    report = get_object_or_404(
        Report.objects.select_related("target_content_type"),
        pk=report_id,
        target_content_type=message_type,
    )
    message = get_object_or_404(
        Message.objects.select_related(
            "conversation__tutor__user",
            "conversation__student__student_profile",
        ),
        pk=report.target_object_id,
    )
    StaffConversationAccessAudit.objects.create(
        actor=request.user,
        report=report,
        conversation=message.conversation,
    )
    return _render_conversation(
        request,
        message.conversation,
        staff_report=report,
    )


@login_required
def staff_reports(request):
    _require_staff_permission(request.user, "community.review_reports")
    reports = staff_report_queryset()
    return render(
        request,
        "community/staff_reports.html",
        {"reports": reports},
    )


@login_required
def moderate_tutor_profile(request, profile_id):
    _require_staff_permission(request.user, "community.moderate_accounts")
    profile = get_object_or_404(
        TutorProfile.objects.select_related("user"),
        pk=profile_id,
    )
    form = ModerationActionForm(
        request.POST if request.method == "POST" else None,
    )
    if request.method == "POST" and form.is_valid():
        try:
            hide_tutor_profile(
                profile_id=profile.pk,
                actor=request.user,
                reason=form.cleaned_data["reason"],
            )
        except ModerationActionError as error:
            form.add_error(None, str(error))
        else:
            messages.success(request, "The tutor profile has been hidden.")
            return redirect("community:staff_reports")
    return render(
        request,
        "community/moderation_confirm.html",
        {
            "form": form,
            "target_label": profile.user.get_full_name() or profile.user.email,
            "action_label": "Hide tutor profile",
        },
    )


@login_required
def moderate_account(request, user_id, action):
    _require_staff_permission(request.user, "community.moderate_accounts")
    if action not in {"suspend", "restore"}:
        raise PermissionDenied
    target_user = get_object_or_404(User, pk=user_id)
    form = ModerationActionForm(
        request.POST if request.method == "POST" else None,
    )
    if request.method == "POST" and form.is_valid():
        service = suspend_account if action == "suspend" else restore_account
        try:
            service(
                user_id=target_user.pk,
                actor=request.user,
                reason=form.cleaned_data["reason"],
            )
        except ModerationActionError as error:
            form.add_error(None, str(error))
        else:
            messages.success(
                request,
                "The account has been "
                f"{'suspended' if action == 'suspend' else 'restored'}.",
            )
            return redirect("community:staff_reports")
    return render(
        request,
        "community/moderation_confirm.html",
        {
            "form": form,
            "target_label": target_user.get_full_name() or target_user.email,
            "action_label": (
                "Suspend account" if action == "suspend" else "Restore account"
            ),
        },
    )
