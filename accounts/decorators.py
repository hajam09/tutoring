from functools import wraps

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied


def verified_email_required(view_func):
    @wraps(view_func)
    def wrapped_view(request, *args, **kwargs):
        if not request.user.is_email_verified:
            raise PermissionDenied
        return view_func(request, *args, **kwargs)

    return login_required(wrapped_view)
