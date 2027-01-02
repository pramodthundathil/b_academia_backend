from celery import shared_task
from django.conf import settings
from django.utils import timezone

from common.tasks import send_email


@shared_task
def send_announcement(announcement_id: int, user_ids: list[int]) -> None:
    from home_auth.models import User
    from notifications.models import Announcement

    item = Announcement.objects.get(pk=announcement_id)
    for email in User.objects.filter(pk__in=user_ids).values_list("email", flat=True):
        send_email.delay(email, item.subject, item.subject, item.body)


@shared_task
def send_notification_emails(notification_ids: list[int], button: str) -> None:
    from notifications.models import Notification

    waiting = (
        Notification.objects.all_tenants()
        .filter(pk__in=notification_ids, emailed_at__isnull=True)
        .select_related("recipient__user")
    )
    for n in waiting:
        user = n.recipient.user
        body = f"Hi {user.get_short_name()},\n\n{n.body}"
        url = f"{settings.WEB_URL}{n.link}" if n.link else ""
        send_email.delay(user.email, n.title, n.title, body, button if url else "", url)
        Notification.objects.all_tenants().filter(pk=n.pk).update(emailed_at=timezone.now())
