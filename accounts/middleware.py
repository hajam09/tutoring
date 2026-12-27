from django.conf import settings
from django.shortcuts import redirect

from .data_protection import (
    has_current_legal_acceptance,
    needs_parent_legal_acceptance,
)


class PrivatePageCacheControlMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.user.is_authenticated:
            response["Cache-Control"] = "private, no-store"
            response["Pragma"] = "no-cache"
            response["Expires"] = "0"
        return response


class CurrentLegalAcceptanceMiddleware:
    exempt_prefixes = (
        "/accounts/legal-acceptance/child-required/",
        "/accounts/logout/",
        "/accounts/profile-pictures/",
        "/accounts/terms/",
        "/accounts/privacy/",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if (
            getattr(settings, "REQUIRE_CURRENT_LEGAL_ACCEPTANCE", True)
            and request.user.is_authenticated
            and request.path != "/accounts/legal-acceptance/"
            and not request.path.startswith(self.exempt_prefixes)
            and not has_current_legal_acceptance(request.user)
        ):
            if needs_parent_legal_acceptance(request.user):
                return redirect("accounts:child_legal_required")
            return redirect("accounts:accept_legal")
        return self.get_response(request)
