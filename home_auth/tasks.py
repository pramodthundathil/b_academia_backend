from celery import shared_task

from common.tasks import send_email


@shared_task
def send_invite(membership_id: int) -> None:
    from home_auth.services import build_invite_url
    from rbac.models import Membership

    m = (
        Membership.objects.all_tenants()
        .select_related("user", "academy", "role")
        .filter(pk=membership_id, status=Membership.Status.INVITED)
        .first()
    )
    if m is None:
        return
    send_email.delay(
        m.user.email,
        f"You're invited to {m.academy.name} on B Academia",
        f"Welcome to {m.academy.name}",
        f"Hi {m.user.get_short_name()},\n\n"
        f"You have been added to {m.academy.name} as {m.role.name}. "
        "Accept the invite to activate your account. The link works for 7 days.",
        "Accept invite",
        build_invite_url(m),
    )


@shared_task
def send_password_reset(user_id: int) -> None:
    from home_auth.models import User
    from home_auth.services import build_reset_url

    user = User.objects.filter(pk=user_id, is_active=True).first()
    if user is None:
        return
    send_email.delay(
        user.email,
        "Reset your B Academia password",
        "Reset your password",
        f"Hi {user.get_short_name()},\n\n"
        "Use the button below to choose a new password. The link works once, for 30 minutes.\n\n"
        "If you did not expect this email, you can ignore it.",
        "Choose a new password",
        build_reset_url(user),
    )
