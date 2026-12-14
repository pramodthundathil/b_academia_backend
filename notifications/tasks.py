from celery import shared_task

from common.tasks import send_email


@shared_task
def send_announcement(announcement_id: int, user_ids: list[int]) -> None:
    from home_auth.models import User
    from notifications.models import Announcement

    item = Announcement.objects.get(pk=announcement_id)
    for email in User.objects.filter(pk__in=user_ids).values_list("email", flat=True):
        send_email.delay(email, item.subject, item.subject, item.body)
