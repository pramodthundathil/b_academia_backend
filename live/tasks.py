from zoneinfo import ZoneInfo

from celery import shared_task
from django.conf import settings
from django.utils import timezone
from django.utils.formats import date_format

from common.tasks import send_email
from home_auth.models import User
from live.models import LiveClass


def format_when(dt, academy) -> str:
    if not dt:
        return ""
    local_dt = timezone.localtime(dt, ZoneInfo(academy.timezone))
    return f"{date_format(local_dt, 'j M Y, g:i A')} ({academy.timezone})"


def live_class_url(live_class: LiveClass) -> str:
    return f"{settings.WEB_URL}/learn/{live_class.course.public_id}/live/{live_class.public_id}"


@shared_task
def send_live_class_emails(live_class_id: int, user_ids: list[int], event: str) -> None:
    """Email eligible course students about a scheduled, updated, live, or cancelled class."""
    lc = (
        LiveClass.objects.all_tenants()
        .select_related("academy", "course", "lesson__subject", "topic")
        .filter(pk=live_class_id)
        .first()
    )
    if lc is None or not user_ids:
        return
    when_text = format_when(lc.scheduled_at, lc.academy)
    topic_line = f"Topic: {lc.topic.title}\n" if lc.topic else ""
    details = (
        f"Course: {lc.course.title}\n"
        f"Lesson: {lc.lesson.title}\n"
        f"{topic_line}"
        f"Scheduled time: {when_text}\n"
        f"Duration: {lc.duration_minutes} minutes"
    )
    url = live_class_url(lc)
    button = "Open live class"

    if event == "scheduled":
        subject = f"Live class scheduled: {lc.title}"
        heading = f"New live class: {lc.title}"
        intro = f'A live class "{lc.title}" has been scheduled for {when_text}.'
    elif event == "rescheduled":
        subject = f"Live class rescheduled: {lc.title}"
        heading = f"Updated live class time: {lc.title}"
        intro = f'The live class "{lc.title}" has a new time: {when_text}.'
    elif event == "started":
        subject = f"Live class started: {lc.title}"
        heading = f"{lc.title} is live now"
        intro = f'Your live class "{lc.title}" (scheduled for {when_text}) has started. Join now.'
        button = "Join live class"
    elif event == "reminder":
        subject = f"Reminder: {lc.title} starts soon"
        heading = "Your live class starts soon"
        intro = f'Your live class "{lc.title}" starts at {when_text}.'
        button = "Join live class"
    else:
        subject = f"Live class cancelled: {lc.title}"
        heading = f"Live class cancelled: {lc.title}"
        intro = f'The live class "{lc.title}" scheduled for {when_text} has been cancelled.'
        button = ""
        url = ""

    users = User.objects.filter(pk__in=user_ids, is_active=True)
    for user in users:
        body = f"Hi {user.get_short_name()},\n\n{intro}\n\n{details}"
        send_email.delay(user.email, subject, heading, body, button, url)


@shared_task(
    autoretry_for=(OSError,),
    retry_backoff=True,
    retry_kwargs={"max_retries": 3},
    ignore_result=True,
)
def close_native_room(room: str) -> None:
    """Close it at once. If this fails, the room closes itself at its next access check."""
    from live import native

    native.close_room(room)


@shared_task(
    autoretry_for=(OSError,),
    retry_backoff=True,
    retry_kwargs={"max_retries": 3},
    ignore_result=True,
)
def remove_from_native_room(room: str, member: str) -> None:
    """Put them out at once, unless the teacher has let them back in the meantime. If this fails,
    they are out at the room's next access check."""
    from live import native
    from liveclass.models import LiveClassParticipant

    if (
        LiveClassParticipant.objects.all_tenants()
        .filter(live_class__public_id=room, membership__public_id=member, removed_at__isnull=False)
        .exists()
    ):
        native.remove_member(room, member)


@shared_task(
    autoretry_for=(OSError,),
    retry_backoff=True,
    retry_kwargs={"max_retries": 5},
    ignore_result=True,
)
def stop_native_recording(room: str, recording: str) -> None:
    """For a recording that may have started although no answer came."""
    from live import native

    native.stop_recording(room, recording)


@shared_task(
    autoretry_for=(OSError,),
    retry_backoff=True,
    retry_kwargs={"max_retries": 3},
    ignore_result=True,
)
def tell_native_room_end(live_class_id: int) -> None:
    """The teacher added time. If this fails, the room learns it at its next access check."""
    from common.context import tenant_context
    from live import native
    from liveclass.duration import times

    lc = LiveClass.objects.all_tenants().get(pk=live_class_id)
    if lc.status == LiveClass.Status.LIVE:
        with tenant_context(lc.academy_id):
            native.set_end(lc, times(lc))


@shared_task
def end_overdue_live_classes() -> int:
    """Every minute: end classes whose time is up, if the realtime service did not."""
    from liveclass.duration import end_overdue_classes

    return end_overdue_classes()


@shared_task
def clear_old_live_events() -> int:
    """Daily: chat and events are kept for LIVE_EVENT_DAYS."""
    from liveclass.services import clear_old_events

    return clear_old_events()


@shared_task
def process_live_class_reminders() -> int:
    """Periodic task: send 10-minute-before reminders for upcoming live classes."""
    from live import services

    return services.send_due_reminders(all_tenants=True)
