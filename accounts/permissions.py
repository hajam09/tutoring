from functools import wraps

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.core.exceptions import PermissionDenied
from django.db.models import Q

from .models import ParentLink

User = get_user_model()


class InteractionPermissionDenied(PermissionDenied):
    pass


def has_active_verified_parent_link(user):
    if not user.is_authenticated or user.role != User.Role.STUDENT:
        return False

    return (
        ParentLink.objects.filter(
            student_id=user.pk,
            status=ParentLink.Status.APPROVED,
            parent__role=User.Role.PARENT,
            parent__is_active=True,
        )
        .filter(
            Q(parent__email_verified_at__isnull=False)
            | Q(parent__is_superuser=True)
        )
        .exists()
    )


def can_interact(user):
    if not user.is_authenticated or not user.is_email_verified:
        return False
    if user.role != User.Role.STUDENT:
        return True
    if not user.student_profile.is_minor:
        return True
    return has_active_verified_parent_link(user)


def interaction_required(view_func):
    @wraps(view_func)
    def wrapped_view(request, *args, **kwargs):
        if not can_interact(request.user):
            raise InteractionPermissionDenied
        return view_func(request, *args, **kwargs)

    return login_required(wrapped_view)


class InteractionRequiredMixin(LoginRequiredMixin):
    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not can_interact(request.user):
            raise InteractionPermissionDenied
        return super().dispatch(request, *args, **kwargs)


def verified_email_required(view_func):
    @wraps(view_func)
    def wrapped_view(request, *args, **kwargs):
        if not request.user.is_email_verified:
            raise PermissionDenied
        return view_func(request, *args, **kwargs)

    return login_required(wrapped_view)


def role_required(*roles):
    def decorator(view_func):
        @wraps(view_func)
        def wrapped_view(request, *args, **kwargs):
            if request.user.role not in roles:
                raise PermissionDenied
            return view_func(request, *args, **kwargs)

        return login_required(wrapped_view)

    return decorator


class VerifiedEmailRequiredMixin(LoginRequiredMixin, UserPassesTestMixin):
    def test_func(self):
        return self.request.user.is_email_verified


class RoleRequiredMixin(LoginRequiredMixin):
    allowed_roles = ()

    def dispatch(self, request, *args, **kwargs):
        if (
            request.user.is_authenticated
            and request.user.role not in self.allowed_roles
        ):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)


class OwnershipRequiredMixin(LoginRequiredMixin):
    owner_field = "user"

    def get_queryset(self):
        queryset = super().get_queryset()
        return queryset.filter(**{self.owner_field: self.request.user})
