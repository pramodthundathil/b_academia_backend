"""How long a class runs. Django alone knows when it ends; the realtime service and the browsers are
told. The end is the start, plus the planned duration, plus what the teacher added."""

from datetime import datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import DateTimeField, DurationField, ExpressionWrapper, F, Max
from django.utils import timezone

from common import audit
from common.background import run_in_background
from common.context import tenant_context
from common.exceptions import BusinessError
from live.models import LiveClass
from live.tasks import tell_native_room_end
from liveclass.models import AttendanceSession, LiveClassEvent
from tenants.services import check_limit


def _added(live_class: LiveClass) -> list[int]:
    """The minutes of each extension."""
    return [
        data["minutes"]
        for data in LiveClassEvent.objects.filter(
            live_class=live_class, type=LiveClassEvent.Type.TIME_EXTENDED
        ).values_list("data", flat=True)
    ]


def _end(live_class: LiveClass, added: list[int]) -> datetime:
    return live_class.started_at + timedelta(minutes=live_class.duration_minutes + sum(added))


def ends_at(live_class: LiveClass) -> datetime:
    return _end(live_class, _added(live_class))


def times(live_class: LiveClass) -> dict:
    """The end of a running class, and what the teacher may still add."""
    added = _added(live_class)
    return {
        "ends_at": _end(live_class, added),
        "extend_minutes": settings.LIVE_EXTEND_MINUTES,
        "extensions_left": max(0, settings.LIVE_MAX_EXTENSIONS - len(added)),
    }


@transaction.atomic
def extend(live_class: LiveClass, *, actor) -> dict:
    lc = (
        LiveClass.objects.select_for_update(of=("self",))
        .select_related("academy")
        .get(pk=live_class.pk)
    )
    now, before = timezone.now(), times(lc) if lc.started_at else None
    if lc.status != LiveClass.Status.LIVE or now >= before["ends_at"]:
        raise BusinessError("Only a live class that is running can get more time.")
    if not before["extensions_left"]:
        raise BusinessError("This class cannot get any more time.")
    check_limit(lc.academy, "live_hours", adding=0)
    minutes = settings.LIVE_EXTEND_MINUTES
    LiveClassEvent.objects.create(
        academy_id=lc.academy_id,
        live_class=lc,
        participant=lc.participants.filter(membership__user=actor).first(),
        type=LiveClassEvent.Type.TIME_EXTENDED,
        data={"minutes": minutes},
        occurred_at=now,
    )
    audit.record(
        "live_class.extended", lc, actor=actor, academy=lc.academy, after={"minutes": minutes}
    )
    transaction.on_commit(lambda: run_in_background(tell_native_room_end, lc.pk))
    return times(lc)


def real_end(live_class: LiveClass, now: datetime) -> datetime:
    """When a class whose time is up really stopped: not now, if nobody noticed for a while."""
    seen = AttendanceSession.objects.filter(participant__live_class=live_class).aggregate(
        last=Max("last_seen_at")
    )["last"]
    end = ends_at(live_class)
    return min(now, max(end, seen or end))


def end_overdue_classes() -> int:
    """For classes that the realtime service did not end, such as those that nobody joined."""
    from live.services import end_if_time_is_up

    planned = ExpressionWrapper(
        F("duration_minutes") * timedelta(minutes=1), output_field=DurationField()
    )
    due = (
        LiveClass.objects.all_tenants()
        .filter(status=LiveClass.Status.LIVE)
        .annotate(planned_end=ExpressionWrapper(F("started_at") + planned, DateTimeField()))
        .filter(planned_end__lte=timezone.now())
    )
    ended = 0
    for live_class in due:
        with tenant_context(live_class.academy_id):
            ended += end_if_time_is_up(live_class)
    return ended
