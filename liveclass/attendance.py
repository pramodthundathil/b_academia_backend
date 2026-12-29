"""Attendance, from the realtime service's own measurements and never from a browser.

The service measures each stay and reports all of it every time: when it began, when the person was
last connected and for how many seconds. So a report that is lost, late or repeated does no harm.
`live.LiveAttendance` holds each student's total, and is always calculated from the stays.
"""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Count, Max, Min, Q, Sum
from django.utils import timezone

from enrollments.models import Enrollment
from live.models import LiveAttendance, LiveClass
from liveclass.models import AttendanceSession, LiveClassParticipant, RoomConnection

# The service reports every 30 seconds. After a longer silence it has stopped.
SILENCE = timedelta(seconds=120)


@dataclass(frozen=True)
class Stay:
    id: str
    member: str
    joined_at: datetime
    seen_at: datetime
    seconds: int
    final: bool = False


def status_for(live_class: LiveClass, seconds: int) -> str:
    """After the class: was the student there for at least half of it?"""
    actual = (
        int((live_class.ended_at - live_class.started_at).total_seconds())
        if live_class.ended_at and live_class.started_at
        else live_class.duration_minutes * 60
    )
    threshold = min(max(30, actual // 2), max(30, live_class.duration_minutes * 30))
    return (
        LiveAttendance.Status.PRESENT if seconds >= threshold else LiveAttendance.Status.LEFT_EARLY
    )


@transaction.atomic
def record_stays(
    live_class: LiveClass, stays: list[Stay], people: dict[str, int], *, everyone: bool = False
) -> None:
    """`people` maps members to participants. `everyone`: whoever is not in `stays` has gone."""
    stays = [s for s in stays if s.member in people]
    if not stays and not everyone:
        return
    # The class first, as ending it does, so the two cannot overlap.
    lc = LiveClass.objects.select_for_update().get(pk=live_class.pk)
    if lc.status not in (LiveClass.Status.LIVE, LiveClass.Status.ENDED):
        return
    scope = Q(participant__in={people[s.member] for s in stays})
    if everyone:
        scope |= Q(participant__live_class=lc, left_at__isnull=True)
    rows = {str(r.public_id): r for r in AttendanceSession.objects.filter(scope)}
    before = {key: _state(r) for key, r in rows.items()}

    for stay in stays:
        row = rows.get(stay.id)
        if row is None:
            row = rows[stay.id] = AttendanceSession(
                academy_id=lc.academy_id,
                public_id=stay.id,
                participant_id=people[stay.member],
                joined_at=stay.joined_at,
                last_seen_at=stay.joined_at,
            )
        if stay.final:  # exact, so it replaces whatever we assumed
            row.last_seen_at = row.left_at = max(stay.seen_at, row.joined_at)
            row.duration_seconds = stay.seconds
        elif row.left_at is None:
            row.last_seen_at = max(row.last_seen_at, stay.seen_at)
            row.duration_seconds = max(row.duration_seconds, stay.seconds)
        if lc.ended_at:
            row.last_seen_at = min(row.last_seen_at, max(lc.ended_at, row.joined_at))
            row.left_at = row.last_seen_at
        longest = math.ceil((row.last_seen_at - row.joined_at).total_seconds())
        row.duration_seconds = min(row.duration_seconds, longest)

    # A person has one open stay at most: the newest. Others ended without a word, in a crash.
    newest: dict[int, AttendanceSession] = {}
    for row in sorted(rows.values(), key=lambda r: r.joined_at):
        if row.left_at is None:
            if old := newest.get(row.participant_id):
                old.left_at = old.last_seen_at
            newest[row.participant_id] = row
    if everyone:
        here = {s.id for s in stays}
        silent = timezone.now() - SILENCE
        for key, row in rows.items():
            # Not at once: they may have joined just after this report was made.
            if row.left_at is None and key not in here and row.last_seen_at < silent:
                row.left_at = row.last_seen_at

    _save(
        AttendanceSession,
        rows,
        before,
        ["last_seen_at", "left_at", "duration_seconds"],
    )
    changed = {r.participant_id for key, r in rows.items() if _state(r) != before.get(key)}
    _add_up(lc, changed)


def _state(row) -> tuple:
    if isinstance(row, RoomConnection):
        return (row.disconnected_at, row.reason)
    return (row.last_seen_at, row.left_at, row.duration_seconds)


def _save(model, rows: dict, before: dict, fields: list[str]) -> None:
    now = timezone.now()
    changed = [r for key, r in rows.items() if key in before and _state(r) != before[key]]
    for row in changed:
        row.updated_at = now
    # Changes first: an old stay must be closed before the same person's new one is added.
    model.objects.bulk_update(changed, [*fields, "updated_at"])
    model.objects.bulk_create([r for key, r in rows.items() if key not in before])


def _add_up(lc: LiveClass, participants: set[int]) -> None:
    """Each student's total. The class must be locked."""
    if not participants:
        return
    totals = {
        t["participant__membership_id"]: t
        for t in AttendanceSession.objects.filter(
            participant__in=participants, participant__role=LiveClassParticipant.Role.STUDENT
        )
        .order_by()
        .values("participant__membership_id")
        .annotate(
            joined=Min("joined_at"),
            seen=Max("last_seen_at"),
            left=Max("left_at"),
            open=Count("pk", filter=Q(left_at__isnull=True)),
            seconds=Sum("duration_seconds"),
        )
    }
    # A student may have an older, closed enrolment too: the newest counts.
    enrollments = {
        student: pk
        for pk, student in Enrollment.objects.filter(course_id=lc.course_id, student__in=totals)
        .order_by("pk")
        .values_list("pk", "student_id")
    }
    rows = {
        r.enrollment.student_id: r
        for r in LiveAttendance.objects.filter(
            live_class=lc, enrollment__student__in=totals
        ).select_related("enrollment")
    }
    now, new, old = timezone.now(), [], []
    for student, total in totals.items():
        row = rows.get(student)
        if row is None:
            if student not in enrollments:
                continue
            row = LiveAttendance(
                academy_id=lc.academy_id, live_class=lc, enrollment_id=enrollments[student]
            )
        (old if row.pk else new).append(row)
        row.joined_at, row.last_seen_at = total["joined"], total["seen"]
        row.left_at = None if total["open"] else total["left"]
        row.duration_seconds = total["seconds"]
        if lc.status == LiveClass.Status.ENDED:
            row.status = status_for(lc, row.duration_seconds)
        elif total["open"]:
            row.status = LiveAttendance.Status.JOINED
        else:
            row.status = LiveAttendance.Status.PRESENT
        row.updated_at = now
    LiveAttendance.objects.bulk_update(
        old, ["status", "joined_at", "last_seen_at", "left_at", "duration_seconds", "updated_at"]
    )
    LiveAttendance.objects.bulk_create(new)


def close_class(lc: LiveClass) -> None:
    """The class has just ended and is locked. The exact times follow from the service in a moment;
    until then, whoever was there lately is taken to have stayed to the end."""
    rows = {
        str(r.public_id): r
        for r in AttendanceSession.objects.filter(participant__live_class=lc, left_at__isnull=True)
    }
    before = {key: _state(r) for key, r in rows.items()}
    for row in rows.values():
        silence = lc.ended_at - row.last_seen_at
        if timedelta(0) < silence <= SILENCE:
            row.duration_seconds += int(silence.total_seconds())
            row.last_seen_at = lc.ended_at
        row.left_at = row.last_seen_at
    _save(AttendanceSession, rows, before, ["last_seen_at", "left_at", "duration_seconds"])
    _add_up(lc, set(lc.participants.values_list("pk", flat=True)))
    # Totals from before stays were kept.
    for row in LiveAttendance.objects.filter(live_class=lc, left_at__isnull=True):
        row.left_at = row.last_seen_at
        row.status = status_for(lc, row.duration_seconds)
        row.save(update_fields=["left_at", "status", "updated_at"])


def record_connections(live_class: LiveClass, events: list[dict], people: dict[str, int]) -> None:
    """For support: which browsers were connected, and why each connection ended."""
    ids = {e["connection"] for e in events}
    rows = {str(r.public_id): r for r in RoomConnection.objects.filter(public_id__in=ids)}
    before = {key: _state(r) for key, r in rows.items()}
    for e in events:
        row = rows.get(e["connection"])
        if e["type"] == "connected":
            if row is None and e["member"] in people:
                rows[e["connection"]] = RoomConnection(
                    academy_id=live_class.academy_id,
                    public_id=e["connection"],
                    participant_id=people[e["member"]],
                    connected_at=e["at"],
                    user_agent=e["browser"],
                )
        elif row is not None:
            row.disconnected_at = max(e["at"], row.connected_at)
            row.reason = e["reason"]
    _save(RoomConnection, rows, before, ["disconnected_at", "reason"])
