from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.models import User

from .forms import EmailPreferenceForm
from .models import Notification


@login_required
def notification_list(request):
    notifications = Notification.objects.filter(
        recipient=request.user,
    ).order_by("-created_at", "-pk")
    page_obj = Paginator(notifications, 25).get_page(request.GET.get("page"))
    response = render(
        request,
        "notifications/list.html",
        {
            "page_obj": page_obj,
            "unread_count": notifications.filter(read_at__isnull=True).count(),
        },
    )
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_POST
def mark_notification_read(request, notification_id):
    notification = get_object_or_404(
        Notification,
        pk=notification_id,
        recipient=request.user,
    )
    if notification.read_at is None:
        Notification.objects.filter(
            pk=notification.pk,
            recipient=request.user,
            read_at__isnull=True,
        ).update(read_at=timezone.now())
    return redirect(notification.safe_link)


@login_required
def email_preferences(request):
    if request.method == "POST":
        form = EmailPreferenceForm(request.POST, instance=request.user)
        if form.is_valid():
            form.save()
            messages.success(request, "Email preferences saved.")
            return redirect("notifications:preferences")
    else:
        form = EmailPreferenceForm(instance=request.user)
    response = render(
        request,
        "notifications/preferences.html",
        {"form": form},
    )
    response["Cache-Control"] = "private, no-store"
    return response
