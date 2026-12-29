"""Our own live rooms: tickets to enter them, and the signed calls to and from `realtime/`.

Django alone decides who may enter. The realtime service trusts nothing the browser says.
"""

import hashlib
import hmac
import json
import time
import urllib.request
import uuid

import jwt
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from common.background import run_in_background
from common.context import tenant_context
from common.exceptions import BusinessError
from courses.selectors import courses_for
from live import selectors
from live.models import LiveClass
from live.tasks import end_overdue_live_classes
from liveclass.models import LiveClassEvent, RoomConnection
from rbac.models import Membership
from rbac.selectors import role_permissions

HOST, STUDENT = "host", "student"
TICKET_AUDIENCE = "live-room"
TICKET_SECONDS = 60
CLOCK_SKEW = 60


def enabled() -> bool:
    return bool(settings.LIVE_REALTIME_SECRET)


def room_limit(live_class: LiveClass) -> int:
    """People in the room at once: what the class allows, within what this server allows."""
    return min(live_class.max_participants, settings.LIVE_MAX_PARTICIPANTS)


def room_access(live_class: LiveClass, membership: Membership, *, role: str) -> dict:
    """What a browser needs to enter the room. The caller has already checked access."""
    if not enabled():
        raise BusinessError("Live rooms are not set up on this server.")
    if live_class.status != LiveClass.Status.LIVE:
        raise BusinessError(
            "This live class has not started yet."
            if live_class.status == LiveClass.Status.SCHEDULED
            else "This live class has ended."
        )
    from liveclass.duration import times

    clock = times(live_class)
    if timezone.now() >= clock["ends_at"]:
        run_in_background(end_overdue_live_classes)
        raise BusinessError("The time of this live class is over.")
    now = int(time.time())
    ticket = jwt.encode(
        {
            "aud": TICKET_AUDIENCE,
            "iat": now,
            "exp": now + TICKET_SECONDS,
            "jti": uuid.uuid4().hex,
            "room": str(live_class.public_id),
            "sub": str(membership.public_id),
            "name": membership.user.full_name,
            "role": role,
            "max": room_limit(live_class),
            "end": _milliseconds(clock["ends_at"]),
        },
        settings.LIVE_REALTIME_SECRET,
        algorithm="HS256",
    )
    return {
        "ws_path": settings.LIVE_REALTIME_PUBLIC_URL + "/rt/ws",
        "ticket": ticket,
        "ice_servers": [],
        # For the class timer. The browser's own clock may be wrong.
        "started_at": live_class.started_at,
        "duration_minutes": live_class.duration_minutes,
        "server_time": timezone.now(),
        **clock,
    }


def _milliseconds(moment) -> int:
    return int(moment.timestamp() * 1000)


def sign(method: str, path: str, body: bytes, timestamp: str) -> str:
    """Covers the method and path, so a signature is good for one call only."""
    message = b"\n".join([method.encode(), path.encode(), timestamp.encode(), body])
    return hmac.new(settings.LIVE_REALTIME_SECRET.encode(), message, hashlib.sha256).hexdigest()


def signature_ok(request) -> bool:
    timestamp = request.headers.get("X-Live-Timestamp", "")
    if not (enabled() and timestamp.isascii() and timestamp.isdigit() and len(timestamp) < 12):
        return False
    if abs(time.time() - int(timestamp)) > CLOCK_SKEW:
        return False
    given = request.headers.get("X-Live-Signature", "").encode()
    expected = sign(request.method, request.path, request.body, timestamp).encode()
    return hmac.compare_digest(expected, given)


def close_room(room: str) -> None:
    _tell_service(f"/internal/rooms/{room}/close", {})


def remove_member(room: str, member: str) -> None:
    _tell_service(f"/internal/rooms/{room}/remove", {"member": member})


def set_end(live_class: LiveClass, clock: dict) -> None:
    _tell_service(
        f"/internal/rooms/{live_class.public_id}/time",
        {"end": _milliseconds(clock["ends_at"]), "extensions_left": clock["extensions_left"]},
    )


def start_recording(room: str, recording: str) -> None:
    _tell_service(f"/internal/rooms/{room}/recording/start", {"recording": recording})


def stop_recording(room: str, recording: str) -> None:
    _tell_service(f"/internal/rooms/{room}/recording/stop", {"recording": recording})


def _tell_service(path: str, data: dict) -> None:
    """A signed call to the realtime service. Raises OSError when it does not work."""
    body, timestamp = json.dumps(data).encode(), str(int(time.time()))
    request = urllib.request.Request(
        settings.LIVE_REALTIME_URL + path,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Live-Timestamp": timestamp,
            "X-Live-Signature": sign("POST", path, body, timestamp),
        },
    )
    with urllib.request.urlopen(request, timeout=5):  # noqa: S310 - address from settings
        pass


def keep_events(events: list[dict]) -> None:
    """Save what the realtime service saw. The same event may arrive more than once."""
    from liveclass.services import record_events

    rooms: dict[str, list[dict]] = {}
    for event in events:
        rooms.setdefault(event["room"], []).append(event)
    classes = LiveClass.objects.all_tenants().filter(public_id__in=rooms)
    for live_class in classes:
        with tenant_context(live_class.academy_id):
            record_events(live_class, rooms[str(live_class.public_id)])


def _stay(message: dict, member: str, *, final: bool = False):
    from liveclass.attendance import Stay

    if not (s := message.get("stay")):
        return None
    joined_at, seen_at = parse_datetime(s["joined_at"]), parse_datetime(s["seen_at"])
    seconds = s["seconds"]
    if not (joined_at and seen_at and isinstance(seconds, int) and 0 <= seconds < 10**7):
        raise ValueError("bad stay")
    return Stay(
        id=str(uuid.UUID(s["id"])),
        member=str(uuid.UUID(member)),
        joined_at=joined_at,
        seen_at=max(joined_at, seen_at),
        seconds=seconds,
        final=final,
    )


def _is_connection(event: dict) -> bool:
    """Connections have a table of their own. Raises ValueError when one is malformed."""
    if event["type"] not in ("connected", "disconnected"):
        return False
    data = event["data"]
    try:
        event["connection"] = str(uuid.UUID(data["connection"]))
        if event["type"] == "connected":
            event["browser"] = str(data["browser"])[:255].replace("\x00", "")
        else:
            event["reason"] = RoomConnection.Reason(data["reason"]).value
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError("bad message") from error
    return True


def parse_events(raw: bytes) -> list[dict]:
    """Raises ValueError when the message is not what the realtime service sends."""
    try:
        events = [
            {
                "id": uuid.UUID(e["id"]),
                "room": str(uuid.UUID(e["room"])),
                "member": str(uuid.UUID(e["member"])),
                "role": e["role"],
                "type": e["type"],
                "at": parse_datetime(e["at"]),
                "data": e["data"] or {},
                "stay": _stay(e, e["member"], final=e["type"] == "left"),
            }
            for e in json.loads(raw)["events"]
        ]
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise ValueError("bad message") from error
    if len(events) > 1000 or any(
        e["role"] not in (HOST, STUDENT)
        or not (e["type"] in LiveClassEvent.Type or _is_connection(e))
        or e["at"] is None
        or not isinstance(e["data"], dict)
        for e in events
    ):
        raise ValueError("bad message")
    return events


def recheck(room: str, members: list[dict]) -> dict:
    """Is the room still open, and who has lost access? The stays of everyone else are recorded."""
    live_class = (
        LiveClass.objects.all_tenants()
        .select_related("academy", "course", "lesson__subject", "topic")
        .filter(public_id=room, status=LiveClass.Status.LIVE)
        .first()
    )
    if live_class is None or live_class.academy.status == "cancelled":
        return {"open": False, "remove": []}
    from live.services import end_if_time_is_up
    from liveclass.attendance import record_stays
    from liveclass.duration import ends_at
    from liveclass.services import participants_of, register

    with tenant_context(live_class.academy_id):
        allowed = {HOST: set(), STUDENT: set()}
        eligible, roles = {}, {}
        if any(m["role"] == STUDENT for m in members):
            eligible = {
                str(e.student.public_id): e.student_id
                for e in selectors.eligible_enrollments(live_class)
            }
        hosts = [m["id"] for m in members if m["role"] == HOST]
        for membership in Membership.objects.filter(
            public_id__in=hosts, status=Membership.Status.ACTIVE, user__is_active=True
        ).select_related("role"):
            if (
                "live.host" in role_permissions(membership.role)
                and courses_for(membership).filter(pk=live_class.course_id).exists()
            ):
                allowed[HOST].add(str(membership.public_id))
                roles[membership.pk] = HOST
        here = {m["id"] for m in members if m["role"] == STUDENT} & eligible.keys()
        removed = register(live_class, {eligible[i]: STUDENT for i in here} | roles)
        allowed[STUDENT] = {i for i in here if eligible[i] not in removed}
        stays = [m["stay"] for m in members if m["stay"]]
        # From a service that does not measure stays yet, an empty list says nothing.
        if stays or not members:
            people = participants_of(live_class, {s.member for s in stays})
            record_stays(live_class, stays, people, everyone=True)
        end = ends_at(live_class)
        if timezone.now() >= end and end_if_time_is_up(live_class):
            return {"open": False, "remove": []}
    return {
        "open": True,
        "remove": [m["id"] for m in members if m["id"] not in allowed[m["role"]]],
        "end": _milliseconds(end),
    }


def parse_recheck(raw: bytes) -> tuple[str, list[dict]]:
    """Raises ValueError when the message is not what the realtime service sends."""
    try:
        data = json.loads(raw)
        room = str(uuid.UUID(data["room"]))
        members = [
            {"id": str(uuid.UUID(m["id"])), "role": m["role"], "stay": _stay(m, m["id"])}
            for m in data["members"]
        ]
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise ValueError("bad message") from error
    if len(members) > 1000 or any(m["role"] not in (HOST, STUDENT) for m in members):
        raise ValueError("bad message")
    return room, members
