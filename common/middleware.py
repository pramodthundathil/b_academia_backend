import time

from django.conf import settings
from django.contrib.auth import logout

from common.context import clean_tenant_context, request_meta_context

CSP = (
    "default-src 'self'; img-src 'self' data:; object-src 'none'; "
    "base-uri 'self'; form-action 'self'; frame-ancestors 'none'; "
    f"script-src 'self' https://{settings.JITSI_DOMAIN}; "
    f"frame-src 'self' https://{settings.JITSI_DOMAIN}"
)


class RequestMetaMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        with request_meta_context(
            request.META.get("REMOTE_ADDR") or None, request.headers.get("User-Agent", "")
        ):
            return self.get_response(request)


class IdleSessionMiddleware:
    """Signs a user out after a period without requests."""

    REFRESH_EVERY = 60  # only rewrite the session once a minute, not on every request

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.user.is_authenticated:
            now = int(time.time())
            last = request.session.get("last_seen", now)
            if now - last > settings.SESSION_IDLE_SECONDS:
                logout(request)
            elif "last_seen" not in request.session or now - last > self.REFRESH_EVERY:
                request.session["last_seen"] = now
        return self.get_response(request)


class ContentSecurityPolicyMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if not request.path.startswith("/admin/"):
            response.headers.setdefault("Content-Security-Policy", CSP)
        return response


class TenantContextMiddleware:
    """Every request starts and ends with no academy, so nothing can leak between requests."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        with clean_tenant_context():
            return self.get_response(request)
