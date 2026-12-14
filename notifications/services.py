from django.db import transaction

from common import audit
from common.background import run_in_background
from common.exceptions import BusinessError
from notifications.models import Announcement
from notifications.tasks import send_announcement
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
