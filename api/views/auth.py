from django.conf import settings
from django.contrib.auth import authenticate
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.signals import user_logged_in
from django.contrib.auth.tokens import default_token_generator
from django.core import signing
from django.db import transaction
from django.utils.http import urlsafe_base64_decode
from rest_framework import exceptions, serializers
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.utils import get_md5_hash_password

from api import auth
from api.permissions import ANY_MEMBER
from api.serializers import AcademySerializer, BrandingSerializer
from common import audit
from common.exceptions import BusinessError
from home_auth import services
from home_auth.models import User
from hr.models import Employee
from rbac.selectors import active_memberships, role_permissions

SELECT_SALT = "academy-selection"


class PublicView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_scope = "login"

    def get_authenticate_header(self, request):
        return "Bearer"  # so a failed sign-in is a 401, not a 403


def _read(view, **fields) -> dict:
    """Validate a small JSON body."""
    s = type("Body", (serializers.Serializer,), fields)(data=view.request.data)
    s.is_valid(raise_exception=True)
    return s.validated_data


def _academies(memberships) -> list[dict]:
    return [
        {"id": str(m.academy.public_id), "name": m.academy.name, "role": m.role.name}
        for m in memberships
    ]


def _signed_in(request, membership) -> Response:
    """Short-lived access token in the body; refresh token in a cookie scripts cannot read."""
    refresh = auth.issue_tokens(membership)
    user_logged_in.send(User, request=request._request, user=membership.user)
    response = Response({"access": str(refresh.access_token)})
    auth.set_refresh_cookie(response, refresh)
    return response


def _password() -> serializers.CharField:
    return serializers.CharField(max_length=128, trim_whitespace=False)


class LoginView(PublicView):
    def post(self, request):
        data = _read(self, email=serializers.EmailField(), password=_password())
        user = authenticate(request._request, username=data["email"], password=data["password"])
        if user is None:
            if getattr(request._request, "login_locked", False):
                raise exceptions.Throttled(
                    detail="Too many failed attempts. Wait 15 minutes, then try again."
                )
            raise exceptions.AuthenticationFailed("That email and password do not match.")
        options = auth.sign_in_options(user)
        if not options:
            raise exceptions.PermissionDenied("You are not an active member of any academy.")
        if len(options) == 1:
            return _signed_in(request, options[0])
        token = signing.dumps(
            [str(user.public_id), get_md5_hash_password(user.password)], salt=SELECT_SALT
        )
        return Response(
            {
                "requires_academy_selection": True,
                "selection_token": token,
                "academies": _academies(options),
            }
        )


class SelectAcademyView(PublicView):
    def post(self, request):
        data = _read(
            self, selection_token=serializers.CharField(), academy_id=serializers.UUIDField()
        )
        try:
            public_id, fingerprint = signing.loads(
                data["selection_token"], salt=SELECT_SALT, max_age=300
            )
        except signing.BadSignature:
            raise exceptions.AuthenticationFailed("Please sign in again.") from None
        user = User.objects.filter(public_id=public_id).first()
        if user is None or get_md5_hash_password(user.password) != fingerprint:
            raise exceptions.AuthenticationFailed("Please sign in again.")
        membership = active_memberships(user).filter(academy__public_id=data["academy_id"]).first()
        if membership is None:
            raise exceptions.NotFound
        return _signed_in(request, membership)


class RefreshView(PublicView):
    throttle_scope = None

    def post(self, request):
        raw = request.COOKIES.get(auth.COOKIE)
        if not raw:
            return Response({"access": None})  # simply not signed in
        refresh = auth.rotate(raw)
        response = Response({"access": str(refresh.access_token)})
        auth.set_refresh_cookie(response, refresh)
        return response


class LogoutView(PublicView):
    throttle_scope = None

    def post(self, request):
        auth.revoke(request.COOKIES.get(auth.COOKIE))
        response = Response(status=204)
        response.delete_cookie(auth.COOKIE, path=auth.COOKIE_PATH, samesite="Strict")
        return response


class SwitchAcademyView(APIView):
    required = {"post": ANY_MEMBER}
    allowed_when_suspended = True

    def post(self, request):
        data = _read(self, academy_id=serializers.UUIDField())
        membership = (
            active_memberships(request.user).filter(academy__public_id=data["academy_id"]).first()
        )
        if membership is None:
            raise exceptions.NotFound
        auth.revoke(request.COOKIES.get(auth.COOKIE))
        return _signed_in(request, membership)


class ChangePasswordView(APIView):
    required = {"post": ANY_MEMBER}
    allowed_when_suspended = True
    throttle_scope = "login"

    @transaction.atomic
    def post(self, request):
        data = _read(self, current=_password(), new=_password())
        user = request.user
        if not user.check_password(data["current"]):
            raise serializers.ValidationError({"current": ["That password is not correct."]})
        validate_new(data["new"], user, "new")
        user.set_password(data["new"])
        user.save(update_fields=["password", "updated_at"])
        audit.record("user.password_changed", user, actor=user, academy=request.academy)
        # The change signs out every device, so give this one a fresh session.
        request.membership.user = user
        refresh = auth.issue_tokens(request.membership)
        response = Response({"access": str(refresh.access_token)})
        auth.set_refresh_cookie(response, refresh)
        return response


def validate_new(password: str, user: User, field: str) -> None:
    from django.core.exceptions import ValidationError

    try:
        validate_password(password, user)
    except ValidationError as exc:
        raise serializers.ValidationError({field: exc.messages}) from None


class ForgotPasswordView(PublicView):
    def post(self, request):
        data = _read(self, email=serializers.EmailField())
        services.request_password_reset(data["email"], request.META.get("REMOTE_ADDR"))
        return Response(status=204)


class ResetPasswordView(PublicView):
    @transaction.atomic
    def post(self, request):
        data = _read(
            self, uid=serializers.CharField(), token=serializers.CharField(), password=_password()
        )
        try:
            pk = int(urlsafe_base64_decode(data["uid"]))
        except ValueError:
            pk = None
        user = User.objects.select_for_update().filter(pk=pk, is_active=True).first()
        if user is None or not default_token_generator.check_token(user, data["token"]):
            raise BusinessError("This link has expired. Ask for a new one.")
        validate_new(data["password"], user, "password")
        user.set_password(data["password"])
        user.save(update_fields=["password", "updated_at"])
        audit.record("user.password_reset", user, actor=user)
        return Response(status=204)


class InviteView(PublicView):
    def get(self, request, token):
        m = services.membership_from_invite(token)
        return Response(
            {
                "academy": m.academy.name,
                "email": m.user.email,
                "role": m.role.name,
                "needs_password": not m.user.has_usable_password(),
            }
        )

    @transaction.atomic
    def post(self, request, token):
        data = _read(self, password=serializers.CharField(required=False, max_length=128))
        m = services.membership_from_invite(token)
        if not m.user.has_usable_password() and data.get("password"):
            validate_new(data["password"], m.user, "password")
        services.accept_invite(token, data.get("password"))
        return Response(status=204)


class MeView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request):
        m = request.membership
        sub = m.academy.subscription
        return Response(
            {
                "user": {"full_name": m.user.full_name, "email": m.user.email},
                "role": {"name": m.role.name, "base_type": m.role.base_type},
                "permissions": sorted(role_permissions(m.role)),
                "is_employee": Employee.objects.filter(membership=m).exists(),
                "academy": {
                    **AcademySerializer(m.academy).data,
                    **BrandingSerializer(m.academy.branding).data,
                    "trial_days_left": sub.trial_days_left if not sub.is_paid_ahead else None,
                },
                "academies": _academies(auth.sign_in_options(m.user)),
                "web_domain": settings.PLATFORM_DOMAIN,
            }
        )
