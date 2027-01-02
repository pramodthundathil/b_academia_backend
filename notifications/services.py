from django.db import transaction
from django.utils import timezone

from common import audit
from common.background import run_in_background
from common.exceptions import BusinessError
from notifications.models import Announcement, Notification
from notifications.tasks import send_announcement, send_notification_emails
from tenants.models import Academy


@transaction.atomic
def broadcast(*, actor, subject: str, body: str, status: str = "", plan=None) -> Announcement:
    """Email the admin of every matching academy. Cancelled academies are never included."""
    owners = Academy.objects.exclude(status=Academy.Status.CANCELLED).filter(owner__is_active=True)
    parts = []
    if status:
        owners = owners.filter(status=status)
        parts.append(f"status {Academy.Status(status).label}")
    if plan:
        owners = owners.filter(subscription__plan=plan)
        parts.append(f"plan {plan.name}")
    ids = list(owners.order_by().values_list("owner_id", flat=True).distinct())
    if not ids:
        raise BusinessError("No academies match this audience.")
    item = Announcement.objects.create(
        subject=subject,
        body=body,
        audience=", ".join(parts).capitalize() or "All academies",
        recipient_count=len(ids),
        sent_by=actor,
    )
    audit.record(
        "announcement.sent",
        item,
        actor=actor,
        after={"audience": item.audience, "recipients": len(ids)},
    )
    transaction.on_commit(lambda: run_in_background(send_announcement, item.pk, ids))
    return item


def notify_members(
    memberships,
    *,
    academy_id: int,
    kind: str,
    title: str,
    body: str = "",
    link: str = "",
    scheduled_at=None,
    live_class=None,
) -> list[Notification]:
    """Create in-app panel notifications for one or more memberships."""
    rows = [
        Notification(
            academy_id=academy_id,
            recipient=m,
            kind=kind,
            title=title[:180],
            body=body,
            link=link[:300],
            scheduled_at=scheduled_at,
            live_class=live_class,
        )
        for m in memberships
    ]
    if not rows:
        return []
    return Notification.objects.bulk_create(rows)


def tell(memberships, *, email: bool = True, button: str = "Open", **message) -> None:
    """An in-app notification, and the same words by email once the change is saved."""
    ids = [n.pk for n in notify_members(memberships, **message)]
    if ids and email:
        transaction.on_commit(lambda: run_in_background(send_notification_emails, ids, button))


def mark_read(notification: Notification) -> Notification:
    if notification.read_at is None:
        notification.read_at = timezone.now()
        notification.save(update_fields=["read_at", "updated_at"])
    return notification


def mark_all_read(membership) -> int:
    return Notification.objects.filter(recipient=membership, read_at__isnull=True).update(
        read_at=timezone.now(), updated_at=timezone.now()
    )
