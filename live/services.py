import secrets
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from common import audit
from common.background import run_in_background
from common.exceptions import BusinessError
from courses import services as course_services
from courses.models import Course, Lesson, Material, Topic
from enrollments.models import Enrollment
from live import native, selectors
from live.models import LiveAttendance, LiveClass
from live.tasks import close_native_room, format_when, send_live_class_emails
from notifications.models import Notification
from notifications.services import notify_members
from tenants.models import UsageCounter
from tenants.services import check_limit

REMINDER_LEAD = timedelta(minutes=10)
HEARTBEAT_CAP_SECONDS = 120


def _room_name(academy) -> str:
    slug = "".join(ch for ch in academy.slug.lower() if ch.isalnum() or ch == "-")[:16].strip("-")
    prefix = f"ba-{slug}" if slug else "ba"
    return f"{prefix}-{secrets.token_hex(6)}"


def _resolve_lesson_topic(course: Course, lesson: Lesson | None, topic: Topic | None):
    if topic is not None:
        if topic.lesson.subject.course_id != course.pk:
            raise BusinessError("This topic is not in this course.")
        if lesson is not None and topic.lesson_id != lesson.pk:
            raise BusinessError("This topic does not belong to the chosen lesson.")
        lesson = topic.lesson
    if lesson is None:
        raise BusinessError("Choose a lesson or topic for the live class.")
    if lesson.subject.course_id != course.pk:
        raise BusinessError("This lesson is not in this course.")
    return lesson, topic


def _notify_eligible(live_class: LiveClass, *, event: str) -> int:
    """Create in-app notifications and queue emails for eligible enrolled students."""
    eligible = selectors.eligible_enrollments(live_class)
    if not eligible:
        return 0
    when_text = format_when(live_class.scheduled_at, live_class.academy)
    topic_part = f" · {live_class.topic.title}" if live_class.topic else ""
    link = f"/learn/{live_class.course.public_id}/live/{live_class.public_id}"
    titles = {
        "scheduled": f"Live class scheduled: {live_class.title}",
        "rescheduled": f"Live class rescheduled: {live_class.title}",
        "started": f"Live now: {live_class.title}",
        "reminder": f"Starts soon: {live_class.title}",
        "cancelled": f"Live class cancelled: {live_class.title}",
    }
    bodies = {
        "scheduled": (
            f"{live_class.course.title} — {live_class.lesson.title}{topic_part} at {when_text}."
        ),
        "rescheduled": (
            f"{live_class.course.title} — {live_class.lesson.title}{topic_part} "
            f"moved to {when_text}."
        ),
        "started": (
            f"{live_class.course.title} — {live_class.lesson.title}{topic_part} is live now. "
            f"Scheduled for {when_text}."
        ),
        "reminder": (
            f"{live_class.course.title} — {live_class.lesson.title}{topic_part} "
            f"starts at {when_text}."
        ),
        "cancelled": (
            f"{live_class.course.title} — {live_class.lesson.title}{topic_part} "
            f"({when_text}) was cancelled."
        ),
    }
    memberships = [e.student for e in eligible]
    notify_members(
        memberships,
        academy_id=live_class.academy_id,
        kind=Notification.Kind.LIVE_CLASS,
        title=titles[event],
        body=bodies[event],
        link=link,
        scheduled_at=live_class.scheduled_at,
        live_class=live_class,
    )
    user_ids = list({e.student.user_id for e in eligible})
    transaction.on_commit(
        lambda lcid=live_class.pk, uids=user_ids, ev=event: run_in_background(
            send_live_class_emails, lcid, uids, ev
        )
    )
    return len(eligible)


@transaction.atomic
def schedule_live_class(
    course: Course,
    *,
    actor,
    lesson: Lesson | None = None,
    topic: Topic | None = None,
    title: str,
    description: str = "",
    scheduled_at,
    duration_minutes: int = 60,
    meeting_url: str = "",
    engine: str = LiveClass.Engine.JITSI,
) -> LiveClass:
    is_native = engine == LiveClass.Engine.NATIVE
    if is_native and not native.enabled():
        raise BusinessError("Academia live rooms are not set up on this server.")
    lesson, topic = _resolve_lesson_topic(course, lesson, topic)
    domain = "" if is_native else settings.JITSI_DOMAIN
    room = _room_name(course.academy)
    url = "" if is_native else meeting_url.strip() or f"https://{domain}/{room}"
    live_class = LiveClass.objects.create(
        academy=course.academy,
        course=course,
        lesson=lesson,
        topic=topic,
        title=title,
        description=description,
        scheduled_at=scheduled_at,
        duration_minutes=duration_minutes,
        host=actor,
        created_by=actor,
        engine=engine,
        room_name=room,
        jitsi_domain=domain,
        meeting_url=url,
    )
    audit.record(
        "live_class.scheduled",
        live_class,
        actor=actor,
        academy=course.academy,
        after={
            "course": course.title,
            "lesson": lesson.title,
            "topic": topic.title if topic else "",
            "scheduled_at": scheduled_at,
        },
    )
    _notify_eligible(live_class, event="scheduled")
    return live_class


@transaction.atomic
def update_live_class(live_class: LiveClass, *, actor, **data) -> LiveClass:
    lc = (
        LiveClass.objects.select_for_update(of=("self",))
        .select_related("academy", "course", "lesson__subject", "topic")
        .get(pk=live_class.pk)
    )
    if lc.status in (LiveClass.Status.ENDED, LiveClass.Status.CANCELLED):
        raise BusinessError("Ended or cancelled live classes cannot be edited.")
    new_lesson = data.pop("lesson", lc.lesson)
    new_topic = data.pop("topic", lc.topic)
    if "lesson" in data or new_lesson != lc.lesson or new_topic != lc.topic:
        new_lesson, new_topic = _resolve_lesson_topic(lc.course, new_lesson, new_topic)
        lc.lesson = new_lesson
        lc.topic = new_topic
    old_scheduled_at = lc.scheduled_at
    for key, value in data.items():
        setattr(lc, key, value)
    lc.save()
    audit.record("live_class.updated", lc, actor=actor, academy=lc.academy)
    if lc.status == LiveClass.Status.SCHEDULED and lc.scheduled_at != old_scheduled_at:
        _notify_eligible(lc, event="rescheduled")
    return lc


@transaction.atomic
def start_live_class(live_class: LiveClass, *, actor) -> LiveClass:
    lc = (
        LiveClass.objects.select_for_update(of=("self",))
        .select_related("academy", "course", "lesson__subject", "topic")
        .get(pk=live_class.pk)
    )
    if lc.status == LiveClass.Status.LIVE:
        return lc
    if lc.status != LiveClass.Status.SCHEDULED:
        raise BusinessError("Only a scheduled live class can be started.")
    check_limit(lc.academy, "live_hours", adding=0)
    lc.status = LiveClass.Status.LIVE
    lc.started_at = timezone.now()
    lc.host = actor
    lc.save(update_fields=["status", "started_at", "host", "updated_at"])
    audit.record("live_class.started", lc, actor=actor, academy=lc.academy)
    _notify_eligible(lc, event="started")
    return lc


def _attendance_status(live_class: LiveClass, duration_seconds: int) -> str:
    actual = (
        int((live_class.ended_at - live_class.started_at).total_seconds())
        if live_class.ended_at and live_class.started_at
        else live_class.duration_minutes * 60
    )
    threshold = min(max(30, actual // 2), max(30, live_class.duration_minutes * 30))
    return (
        LiveAttendance.Status.PRESENT
        if duration_seconds >= threshold
        else LiveAttendance.Status.LEFT_EARLY
    )


@transaction.atomic
def end_live_class(live_class: LiveClass, *, actor) -> LiveClass:
    lc = (
        LiveClass.objects.select_for_update(of=("self",))
        .select_related("academy")
        .get(pk=live_class.pk)
    )
    if lc.status == LiveClass.Status.ENDED:
        return lc
    if lc.status != LiveClass.Status.LIVE:
        raise BusinessError("Only a live session that is running can be ended.")
    now = timezone.now()
    lc.status = LiveClass.Status.ENDED
    lc.ended_at = now
    lc.save(update_fields=["status", "ended_at", "updated_at"])

    open_rows = list(LiveAttendance.objects.select_for_update().filter(live_class=lc))
    for row in open_rows:
        if row.left_at is None:
            delta = max(0, int((now - row.last_seen_at).total_seconds()))
            row.duration_seconds += min(delta, HEARTBEAT_CAP_SECONDS)
            row.left_at = now
            row.last_seen_at = now
        row.status = _attendance_status(lc, row.duration_seconds)
        row.save(
            update_fields=["duration_seconds", "left_at", "last_seen_at", "status", "updated_at"]
        )

    minutes = max(1, round((now - (lc.started_at or now)).total_seconds() / 60))
    period = now.strftime("%Y-%m")
    counter, _ = UsageCounter.objects.all_tenants().get_or_create(
        academy=lc.academy, period=period, defaults={"live_minutes": 0}
    )
    UsageCounter.objects.all_tenants().filter(pk=counter.pk).update(
        live_minutes=F("live_minutes") + minutes
    )
    audit.record(
        "live_class.ended",
        lc,
        actor=actor,
        academy=lc.academy,
        after={"duration_minutes": minutes},
    )
    if lc.engine == LiveClass.Engine.NATIVE:
        transaction.on_commit(
            lambda room=str(lc.public_id): run_in_background(close_native_room, room)
        )
    return lc


@transaction.atomic
def cancel_live_class(live_class: LiveClass, *, actor) -> LiveClass:
    lc = (
        LiveClass.objects.select_for_update(of=("self",))
        .select_related("academy", "course", "lesson__subject", "topic")
        .get(pk=live_class.pk)
    )
    if lc.status != LiveClass.Status.SCHEDULED:
        raise BusinessError("Only a scheduled live class can be cancelled.")
    lc.status = LiveClass.Status.CANCELLED
    lc.cancelled_at = timezone.now()
    lc.save(update_fields=["status", "cancelled_at", "updated_at"])
    audit.record("live_class.cancelled", lc, actor=actor, academy=lc.academy)
    _notify_eligible(lc, event="cancelled")
    return lc


def _require_student_access(live_class: LiveClass, enrollment: Enrollment) -> None:
    allowed, reason = selectors.student_live_access(live_class, enrollment)
    if not allowed:
        code = "payment_required" if "Payment" in reason else "lesson_locked"
        raise PermissionDenied(reason, code)


def enter_native_room(live_class: LiveClass, enrollment: Enrollment) -> dict:
    """Entering is not attendance: only a real connection to the room will count."""
    _require_student_access(live_class, enrollment)
    return native.room_access(live_class, enrollment.student, role=native.STUDENT)


@transaction.atomic
def join_live_class(live_class: LiveClass, enrollment: Enrollment) -> LiveAttendance:
    _require_student_access(live_class, enrollment)
    if live_class.status == LiveClass.Status.SCHEDULED:
        raise BusinessError("This live class has not started yet.")
    if live_class.status in (LiveClass.Status.ENDED, LiveClass.Status.CANCELLED):
        raise BusinessError("This live class has ended.")
    now = timezone.now()
    row, created = LiveAttendance.objects.get_or_create(
        live_class=live_class,
        enrollment=enrollment,
        defaults={
            "academy_id": live_class.academy_id,
            "status": LiveAttendance.Status.JOINED,
            "joined_at": now,
            "last_seen_at": now,
        },
    )
    if not created:
        row.status = LiveAttendance.Status.JOINED
        row.last_seen_at = now
        row.left_at = None
        row.save(update_fields=["status", "last_seen_at", "left_at", "updated_at"])
    return row


@transaction.atomic
def heartbeat_live_class(live_class: LiveClass, enrollment: Enrollment) -> LiveAttendance:
    _require_student_access(live_class, enrollment)
    if live_class.status != LiveClass.Status.LIVE:
        raise BusinessError("This live class is not live now.")
    if live_class.engine == LiveClass.Engine.NATIVE:
        raise BusinessError("Attendance in this room is not reported by the browser.")
    now = timezone.now()
    row = (
        LiveAttendance.objects.select_for_update()
        .filter(live_class=live_class, enrollment=enrollment)
        .first()
    )
    if row is None:
        return join_live_class(live_class, enrollment)
    if row.left_at is None:
        delta = max(0, int((now - row.last_seen_at).total_seconds()))
        row.duration_seconds += min(delta, HEARTBEAT_CAP_SECONDS)
    row.status = LiveAttendance.Status.JOINED
    row.last_seen_at = now
    row.left_at = None
    row.save(update_fields=["duration_seconds", "status", "last_seen_at", "left_at", "updated_at"])
    return row


@transaction.atomic
def leave_live_class(live_class: LiveClass, enrollment: Enrollment) -> LiveAttendance | None:
    row = (
        LiveAttendance.objects.select_for_update()
        .filter(live_class=live_class, enrollment=enrollment)
        .first()
    )
    if row is None:
        return None
    now = timezone.now()
    if row.left_at is None:
        delta = max(0, int((now - row.last_seen_at).total_seconds()))
        row.duration_seconds += min(delta, HEARTBEAT_CAP_SECONDS)
        row.left_at = now
        row.last_seen_at = now
    row.status = (
        _attendance_status(live_class, row.duration_seconds)
        if live_class.status == LiveClass.Status.ENDED
        else LiveAttendance.Status.PRESENT
    )
    row.save(update_fields=["duration_seconds", "left_at", "last_seen_at", "status", "updated_at"])
    return row


@transaction.atomic
def attach_recording(
    live_class: LiveClass,
    *,
    actor,
    file_name: str,
    size: int,
    duration_seconds: int = 0,
    title: str = "",
) -> Material:
    lc = (
        LiveClass.objects.select_for_update(of=("self",))
        .select_related("academy", "course", "topic")
        .get(pk=live_class.pk)
    )
    if lc.status == LiveClass.Status.CANCELLED:
        raise BusinessError("A cancelled live class cannot have a recording.")
    old = lc.recording
    material = course_services.add_material(
        lc.course,
        actor=actor,
        kind=Material.Kind.RECORDING,
        title=title or f"{lc.title} (Recording)",
        topic=lc.topic,
        file_name=file_name,
        size=size,
        duration_seconds=duration_seconds,
        is_required=False,
    )
    lc.recording = material
    lc.save(update_fields=["recording", "updated_at"])
    if old and not old.ready:
        old.delete()
    audit.record(
        "live_class.recording_started",
        lc,
        actor=actor,
        academy=lc.academy,
        after={"material": str(material.public_id), "file_name": file_name},
    )
    return material


def send_due_reminders(*, all_tenants: bool = False) -> int:
    now = timezone.now()
    qs = LiveClass.objects.all_tenants() if all_tenants else LiveClass.objects
    due = list(
        qs.filter(
            status=LiveClass.Status.SCHEDULED,
            reminder_sent_at__isnull=True,
            scheduled_at__lte=now + REMINDER_LEAD,
            scheduled_at__gt=now - timedelta(minutes=30),
        ).select_related("academy", "course", "lesson__subject", "topic")
    )
    sent = 0
    for lc in due:
        with transaction.atomic():
            locked = (
                LiveClass.objects.all_tenants()
                .select_for_update(of=("self",))
                .select_related("academy", "course", "lesson__subject", "topic")
                .filter(pk=lc.pk, reminder_sent_at__isnull=True, status=LiveClass.Status.SCHEDULED)
                .first()
            )
            if locked is None:
                continue
            locked.reminder_sent_at = now
            locked.save(update_fields=["reminder_sent_at", "updated_at"])
            _notify_eligible(locked, event="reminder")
            sent += 1
    return sent
