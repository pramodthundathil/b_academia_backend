from django.contrib.auth.signals import user_logged_in, user_login_failed
from django.dispatch import receiver

from home_auth.models import LoginHistory, UserManager


def _meta(request) -> dict:
    if request is None:
        return {}
    return {
        "ip": request.META.get("REMOTE_ADDR") or None,
        "user_agent": request.headers.get("User-Agent", "")[:255],
    }


@receiver(user_logged_in)
def log_success(sender, request, user, **kwargs):
    LoginHistory.objects.create(user=user, identifier=user.email, success=True, **_meta(request))


@receiver(user_login_failed)
def log_failure(sender, credentials, request=None, **kwargs):
    # Attempts made while locked are not counted, so the lock always ends after 15 minutes.
    if getattr(request, "login_locked", False):
        return
    identifier = UserManager.clean_email(credentials.get("username") or credentials.get("email"))
    LoginHistory.objects.create(identifier=identifier[:254], success=False, **_meta(request))
