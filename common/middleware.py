import time
from ipaddress import ip_address

from django.conf import settings
from django.contrib.auth import logout

from common.context import clean_tenant_context, request_meta_context

CSP = (
    "default-src 'self'; img-src 'self' data:; object-src 'none'; "
    "base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
)


def is_ip(address: str) -> bool:
    try:
        ip_address(address)
    except ValueError:
        return False
    return True


class VisitorAddressMiddleware:
    """Behind our proxy, REMOTE_ADDR is the proxy. Puts the visitor's address there instead.

    Only the last address in the header is the proxy's own; a visitor can invent the others.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        address = request.META.get("HTTP_X_FORWARDED_FOR", "").rsplit(",", 1)[-1].strip()
        if is_ip(address):
            request.META["REMOTE_ADDR"] = address
        return self.get_response(request)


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
