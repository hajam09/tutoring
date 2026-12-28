from django.contrib import admin
from django.shortcuts import render
from django.conf import settings
from django.urls import include, path

from accounts.permissions import InteractionPermissionDenied
from . import views

urlpatterns = [
    path('admin/', admin.site.urls),
    path("accounts/", include("accounts.urls")),
    path("tutors/", include("tutors.urls")),
    path("bookings/", include("bookings.urls")),
    path("payments/", include("payments.urls")),
    path("community/", include("community.urls")),
    path("notifications/", include("notifications.urls")),
    path('', views.home, name='home'),
]

if settings.DEBUG:
    import debug_toolbar
    urlpatterns += [
        path('__debug__/', include(debug_toolbar.urls)),
    ]

handler403 = "tutoring.urls.permission_denied"
handler404 = "tutoring.urls.page_not_found"


def permission_denied(request, exception=None):
    if isinstance(exception, InteractionPermissionDenied):
        return render(
            request,
            "accounts/interaction_denied.html",
            status=403,
        )
    return render(request, "403.html", status=403)


def page_not_found(request, exception=None):
    return render(request, "404.html", status=404)
