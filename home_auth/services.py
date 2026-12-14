from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.core import signing
from django.core.cache import cache
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from common import audit
from common.background import run_in_background
from common.exceptions import BusinessError
from home_auth.models import User, UserManager
from rbac.models import Membership

INVITE_SALT = "academy-invite"


def build_invite_url(membership: Membership) -> str:
    token = signing.dumps(str(membership.public_id), salt=INVITE_SALT)
    return settings.WEB_URL + reverse("home_auth:invite", args=[token])


def build_reset_url(user: User) -> str:
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    path = reverse("home_auth:password_reset_confirm", args=[uid, token])
    # Super Admins use the Django panel; everyone else uses the React app (same paths).
    base = settings.SITE_URL if user.is_platform_admin else settings.WEB_URL
    return base + path


def membership_from_invite(token: str) -> Membership:
    try:
        public_id = signing.loads(token, salt=INVITE_SALT, max_age=settings.INVITE_MAX_AGE)
    except signing.BadSignature:  # also covers expired signatures
        raise BusinessError("This invite link is not valid or has expired.") from None
    membership = (
        Membership.objects.all_tenants()
        .select_related("user", "academy", "role")
        .filter(public_id=public_id)
        .first()
    )
    if membership is None or membership.status != Membership.Status.INVITED:
        raise BusinessError("This invite has already been used or was withdrawn.")
    if membership.academy.status == "cancelled" or not membership.user.is_active:
        raise BusinessError("This invite is no longer available.")
    return membership


@transaction.atomic
def accept_invite(token: str, password: str | None) -> Membership:
    """Activate the membership. New people set a password; existing users keep theirs."""
    membership = membership_from_invite(token)
    locked = Membership.objects.all_tenants().select_for_update().get(pk=membership.pk)
    if locked.status != Membership.Status.INVITED:
        raise BusinessError("This invite has already been used or was withdrawn.")
    user = membership.user
    if not user.has_usable_password():
        if not password:
            raise BusinessError("Please set a password.")
        user.set_password(password)
    user.email_verified = True
    user.save()
    locked.status = Membership.Status.ACTIVE
    locked.joined_at = timezone.now()
    locked.save()
    audit.record("invite.accepted", membership, actor=user, academy=membership.academy)
    return membership


def queue_invite(membership: Membership) -> None:
    from home_auth.tasks import send_invite

    transaction.on_commit(lambda: run_in_background(send_invite, membership.pk))


def queue_password_reset(user: User) -> None:
    from home_auth.tasks import send_password_reset

    transaction.on_commit(lambda: run_in_background(send_password_reset, user.pk))


@transaction.atomic
def set_user_active(user: User, active: bool, *, actor: User, reason: str) -> None:
    if user.pk == actor.pk:
        raise BusinessError("You cannot lock your own account.")
    before = {"is_active": user.is_active}
    user.is_active = active
    user.save(update_fields=["is_active", "updated_at"])
    audit.record(
        "user.unlocked" if active else "user.locked",
        user,
        actor=actor,
        before=before,
        after={"is_active": active},
        reason=reason,
    )


@transaction.atomic
def force_password_reset(user: User, *, actor: User, reason: str) -> None:
    """Invalidate the current password, which also ends open sessions, and email a reset link."""
    if user.pk == actor.pk:
        raise BusinessError("Use 'Change password' for your own account.")
    if not user.is_active:
        raise BusinessError("Unlock this account before resetting its password.")
    user.set_unusable_password()
    user.save(update_fields=["password", "updated_at"])
    audit.record("user.password_reset_forced", user, actor=actor, reason=reason)
    queue_password_reset(user)


def request_password_reset(email: str, ip: str | None) -> None:
    """Email a reset link. Silent when the account does not exist or asks too often:
    at most 3 emails per address and 10 per IP, every 10 minutes."""
    email = UserManager.clean_email(email)
    for key, limit in ((f"reset:e:{email}", 3), (f"reset:ip:{ip}", 10)):
        cache.add(key, 0, 600)
        if cache.incr(key) > limit:
            return
    user = User.objects.filter(email=email, is_active=True).first()
    if user:
        queue_password_reset(user)
