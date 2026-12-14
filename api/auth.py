"""JWT sign-in for academy people. Super Admins use the session-based panel instead."""

from django.conf import settings
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.utils import get_md5_hash_password

from common.context import set_current_academy
from rbac.models import Membership
from rbac.selectors import active_memberships

COOKIE = "refresh"
COOKIE_PATH = "/api/v1/auth/"


def membership_for(token) -> Membership:
    """The live membership behind a token. Fails as soon as access is withdrawn."""
    membership = (
        Membership.objects.all_tenants()
        .select_related("user", "role", "academy")
        .filter(
            public_id=token.get("membership_id"),
            user__public_id=token.get(api_settings.USER_ID_CLAIM),
            status=Membership.Status.ACTIVE,
            user__is_active=True,
        )
        .exclude(academy__status="cancelled")
        .first()
    )
    if membership is None or token.get(api_settings.REVOKE_TOKEN_CLAIM) != get_md5_hash_password(
        membership.user.password
    ):
        raise AuthenticationFailed("Please sign in again.")
    return membership


class AcademyJWTAuthentication(JWTAuthentication):
    """Sets request.user, request.membership and request.academy with one query."""

    def authenticate(self, request):
        header = self.get_header(request)
        raw = self.get_raw_token(header) if header else None
        if raw is None:
            return None
        token = self.get_validated_token(raw)
        membership = membership_for(token)
        request.membership, request.academy = membership, membership.academy
        set_current_academy(membership.academy_id)
        return membership.user, token


def issue_tokens(membership: Membership) -> RefreshToken:
    refresh = RefreshToken.for_user(membership.user)
    refresh["academy_id"] = str(membership.academy.public_id)
    refresh["membership_id"] = str(membership.public_id)
    refresh["role"] = membership.role.base_type
    return refresh


def rotate(raw: str) -> RefreshToken:
    """Swap a refresh token for a new one. The old one can never be used again."""
    try:
        old = RefreshToken(raw)
    except TokenError:
        raise AuthenticationFailed("Please sign in again.") from None
    membership = membership_for(old)
    old.blacklist()
    return issue_tokens(membership)


def revoke(raw: str | None) -> None:
    if not raw:
        return
    try:
        RefreshToken(raw).blacklist()
    except TokenError:
        pass  # already invalid


def set_refresh_cookie(response, refresh: RefreshToken) -> None:
    response.set_cookie(
        COOKIE,
        str(refresh),
        max_age=int(refresh.lifetime.total_seconds()),
        path=COOKIE_PATH,
        httponly=True,
        secure=settings.REFRESH_COOKIE_SECURE,
        samesite="Strict",
    )


def sign_in_options(user) -> list[Membership]:
    return list(active_memberships(user)[:50])
