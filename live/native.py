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

from common.context import tenant_context
from common.exceptions import BusinessError
from courses.selectors import courses_for
from live import selectors
from live.models import LiveClass
from liveclass.models import LiveClassEvent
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
        },
        settings.LIVE_REALTIME_SECRET,
        algorithm="HS256",
    )
    return {
        "ws_path": "/rt/ws",
        "ticket": ticket,
        "ice_servers": [],
        # For the class timer. The browser's own clock may be wrong.
        "started_at": live_class.started_at,
        "duration_minutes": live_class.duration_minutes,
        "server_time": timezone.now(),
    }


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
            }
            for e in json.loads(raw)["events"]
        ]
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise ValueError("bad message") from error
    if len(events) > 1000 or any(
        e["role"] not in (HOST, STUDENT)
        or e["type"] not in LiveClassEvent.Type
        or e["at"] is None
        or not isinstance(e["data"], dict)
        for e in events
    ):
        raise ValueError("bad message")
    return events


def recheck(room: str, members: list[dict]) -> dict:
    """Is the room still open, and who has lost access? Everyone else is recorded as present."""
    live_class = (
        LiveClass.objects.all_tenants()
        .select_related("academy", "course", "lesson__subject", "topic")
        .filter(public_id=room, status=LiveClass.Status.LIVE)
        .first()
    )
    if live_class is None or live_class.academy.status == "cancelled":
        return {"open": False, "remove": []}
    from live import services  # it imports this module
    from liveclass.services import register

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
        services.record_presence(live_class, allowed[STUDENT])
    return {"open": True, "remove": [m["id"] for m in members if m["id"] not in allowed[m["role"]]]}


def parse_recheck(raw: bytes) -> tuple[str, list[dict]]:
    """Raises ValueError when the message is not what the realtime service sends."""
    try:
        data = json.loads(raw)
        room = str(uuid.UUID(data["room"]))
        members = [{"id": str(uuid.UUID(m["id"])), "role": m["role"]} for m in data["members"]]
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise ValueError("bad message") from error
    if len(members) > 1000 or any(m["role"] not in (HOST, STUDENT) for m in members):
        raise ValueError("bad message")
    return room, members
