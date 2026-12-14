from django.conf import settings
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.hashers import make_password
from django.core.exceptions import PermissionDenied
from django.utils import timezone

from home_auth.models import LoginHistory, UserManager


def is_locked(identifier: str, ip: str | None) -> bool:
    failures = LoginHistory.objects.filter(
        identifier=identifier,
        success=False,
        created_at__gte=timezone.now() - settings.LOGIN_LOCKOUT_WINDOW,
    )
    # A successful login clears the earlier failures.
    last_ok = (
        LoginHistory.objects.filter(identifier=identifier, success=True, ip=ip)
        .order_by("-created_at")
        .values_list("created_at", flat=True)
        .first()
    )
    from_ip = failures.filter(ip=ip)
    if last_ok:
        from_ip = from_ip.filter(created_at__gt=last_ok)
    return (
        from_ip.count() >= settings.LOGIN_MAX_FAILURES
        or failures.count() >= settings.LOGIN_MAX_FAILURES_PER_IDENTIFIER
    )


class LockoutBackend(ModelBackend):
    """Email login that locks for 15 minutes after repeated failures. Covers every login form."""

    def authenticate(self, request, username=None, password=None, **kwargs):
        identifier = UserManager.clean_email(username or kwargs.get("email") or "")
        if not identifier or password is None:
            return None
        ip = request.META.get("REMOTE_ADDR") if request else None
        if request is not None and is_locked(identifier, ip):
            request.login_locked = True
            make_password(password)  # same cost as a real check
            raise PermissionDenied
        return super().authenticate(request, username=identifier, password=password)
