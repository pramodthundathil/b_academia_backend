"""Attendance: counted from stays that the realtime service measured, and its reports."""

import json
import time
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from live import native
from live.models import LiveAttendance, LiveClass
from liveclass.models import AttendanceSession, LiveClassEvent, RoomConnection
from liveclass.services import clear_old_events

START = timezone.now().replace(microsecond=0)


def at(seconds):
    return START + timedelta(seconds=seconds)


class Room:
    """A running class, and the reports about it."""

    def __init__(self, client, trainer, world, monkeypatch):
        self.client, self.trainer, self.patch = client, trainer, monkeypatch
        self.clock(0)
        res = trainer.post(
            "/api/v1/live-classes/",
            {
                "topic": str(world.topics[0].public_id),
                "title": "Attendance",
                "scheduled_at": START.isoformat(),
                "duration_minutes": 10,
            },
            format="json",
        )
        self.id = res.json()["id"]
        self.url = f"/api/v1/live-classes/{self.id}"
        assert trainer.post(f"{self.url}/start/").status_code == 200

    def clock(self, seconds):
        self.patch.setattr(timezone, "now", lambda: at(seconds))

    def _post(self, path, data):
        path = f"/api/v1/internal/live/{path}/"
        body, stamp = json.dumps(data).encode(), str(int(time.time()))
        headers = {
            "X-Live-Timestamp": stamp,
            "X-Live-Signature": native.sign("POST", path, body, stamp),
        }
        return self.client.post(path, body, content_type="application/json", headers=headers)

    def report(self, *stays, now):
        """The regular one: everyone who is inside."""
        self.clock(now)
        members = [
            {"id": str(s["who"].member.public_id), "role": s["role"], "stay": shown(s)}
            for s in stays
        ]
        res = self._post("recheck", {"room": self.id, "members": members})
        assert res.status_code == 200, res.content
        return res.json()

    def happen(self, *events, status=200):
        assert self._post("events", {"events": list(events)}).status_code == status

    def event(self, stay, kind, now, **data):
        event = {
            "id": str(uuid4()),
            "room": self.id,
            "type": kind,
            "member": str(stay["who"].member.public_id),
            "role": stay["role"],
            "at": at(now).isoformat(),
            "data": data,
        }
        return event | ({"stay": shown(stay)} if kind in ("joined", "left") else {})

    def end(self, now):
        self.clock(now)
        assert self.trainer.post(f"{self.url}/end/").status_code == 200

    def rows(self, query="", path="attendance/"):
        res = self.trainer.get(f"{self.url}/{path}{query}")
        assert res.status_code == 200, res.json()
        return res.json()

    def row(self, who):
        [row] = [r for r in self.rows()["results"] if r["id"] == str(who.enrollment.public_id)]
        return row


def shown(s):
    return {
        "id": s["id"],
        "joined_at": at(s["joined"]).isoformat(),
        "seen_at": at(s["seen"]).isoformat(),
        "seconds": s["seconds"],
    }


def stay(who, joined, seen, seconds=None, key=None, role="student"):
    return {
        "who": who,
        "id": key or str(uuid4()),
        "joined": joined,
        "seen": seen,
        "seconds": seen - joined if seconds is None else seconds,
        "role": role,
    }


@pytest.fixture
def room(client, trainer, world, monkeypatch):
    return Room(client, trainer, world, monkeypatch)


def test_only_connected_time_counts(room, make_student):
    student = make_student()
    first = stay(student, 10, 10)
    room.report(first, now=10)
    first.update(seen=130, seconds=90)  # 30 seconds without a connection
    room.report(first, now=130)
    row = room.row(student)
    assert (row["status"], row["left_at"], row["duration_seconds"]) == ("joined", None, 90)

    first.update(seen=200, seconds=160)
    room.happen(room.event(first, "left", 220, reason="lost"))
    assert room.row(student)["status"] == "present"  # so far; the class decides at its end
    second = stay(student, 300, 300)
    room.happen(room.event(second, "joined", 300))
    assert room.row(student)["status"] == "joined"
    second.update(seen=400, seconds=100)
    room.happen(room.event(second, "left", 400, reason="left"))
    row = room.row(student)
    assert (row["duration_seconds"], row["stays"]) == (260, 2)
    assert datetime.fromisoformat(row["joined_at"]) == at(10)
    kept = room.rows(path=f"attendance/{row['id']}/stays/")["results"]
    assert [s["duration_seconds"] for s in kept] == [160, 100]


def test_repeats_and_late_reports_change_nothing(room, make_student):
    student = make_student()
    one, two = stay(student, 0, 100), stay(student, 150, 200)
    early = {**one, "seen": 40, "seconds": 40}
    events = [
        room.event({**one, "seen": 0, "seconds": 0}, "joined", 0),
        room.event(one, "left", 100, reason="left"),
        room.event({**two, "seen": 150, "seconds": 0}, "joined", 150),
    ]
    room.report(two, now=200)  # overtakes the events of both stays
    room.happen(*events)
    room.happen(*events)
    room.happen(room.event(early, "joined", 0))
    room.report(two, now=200)
    row = room.row(student)
    assert (row["duration_seconds"], row["stays"], row["status"]) == (150, 2, "joined")
    assert LiveClassEvent.objects.all_tenants().filter(type="left").count() == 1


def test_a_crash_ends_the_stay_when_last_seen(room, make_student):
    crashed, silent = make_student(), make_student()
    room.report(stay(crashed, 0, 60), stay(silent, 0, 60), now=60)
    # The service starts again and knows nothing of them. One comes back.
    back = stay(crashed, 90, 90)
    room.happen(room.event(back, "joined", 90))
    room.report({**back, "seen": 100, "seconds": 10}, now=100)
    assert room.row(silent)["status"] == "joined"  # too early to say
    room.report({**back, "seen": 300, "seconds": 210}, now=300)
    assert (room.row(crashed)["duration_seconds"], room.row(crashed)["stays"]) == (270, 2)
    row = room.row(silent)
    assert row["duration_seconds"] == 60 and row["left_at"] is not None


def test_the_end_of_the_class(room, make_student):
    stays_on, leaves, never, old = (make_student() for _ in range(4))
    a, b, c = stay(stays_on, 0, 570), stay(leaves, 0, 60), stay(old, 0, 300)
    room.report(a, stay(leaves, 0, 0, key=b["id"]), c, now=0)
    room.happen(room.event(b, "left", 60, reason="left"))
    room.report(a, now=570)
    assert room.row(never)["status"] == "not_joined"
    room.end(600)
    # Until the exact time arrives, whoever was seen lately stayed to the end.
    assert room.row(stays_on)["duration_seconds"] == 600
    assert room.row(old)["duration_seconds"] == 300
    exact = {**a, "seen": 602, "seconds": 590}
    room.happen(room.event(exact, "left", 602, reason="class_ended"))
    room.happen(room.event(exact, "left", 602, reason="class_ended"))
    rows = {r["id"]: r for r in room.rows()["results"]}
    of = [rows[str(s.enrollment.public_id)] for s in (stays_on, leaves, never, old)]
    assert [r["status"] for r in of] == ["present", "left_early", "absent", "present"]
    assert [r["duration_seconds"] for r in of] == [590, 60, 0, 300]
    ended = LiveClass.objects.all_tenants().get().ended_at
    assert AttendanceSession.objects.all_tenants().get(public_id=a["id"]).left_at == ended


def test_time_cannot_be_longer_than_the_stay(room, make_student):
    student = make_student()
    room.report(stay(student, 0, 30, seconds=5000), now=30)
    assert room.row(student)["duration_seconds"] == 30


def test_teachers_are_measured_but_not_in_the_report(room, trainer, make_student):
    make_student()
    room.report(stay(trainer, 0, 50, role="host"), now=50)
    assert AttendanceSession.objects.all_tenants().get().duration_seconds == 50
    assert not LiveAttendance.objects.all_tenants().exists()
    assert room.rows()["count"] == 1


def test_a_service_without_stays_still_works(room, make_student):
    student = make_student()
    message = {"id": str(student.member.public_id), "role": "student"}
    res = room._post("recheck", {"room": room.id, "members": [message]})
    assert (res.json()["open"], res.json()["remove"]) == (True, [])


def test_bad_stays_are_refused(room, make_student):
    good = room.event(stay(make_student(), 0, 10), "left", 10, reason="left")
    for wrong in ({"id": "x"}, {"seconds": -1}, {"seconds": "9"}, {"seen_at": "soon"}):
        room.happen({**good, "stay": {**good["stay"], **wrong}}, status=400)
    room.happen({**good, "type": "connected", "data": {"browser": "x"}}, status=400)
    bad_reason = {"connection": str(uuid4()), "reason": "bored"}
    room.happen({**good, "type": "disconnected", "data": bad_reason}, status=400)


def test_connections_are_kept_for_support(room, make_student, settings):
    s, key = stay(make_student(), 0, 10), str(uuid4())
    opened = room.event(s, "connected", 0, connection=key, browser="Firefox")
    closed = room.event(s, "disconnected", 10, connection=key, reason="lost")
    room.happen(opened)
    room.happen(opened, closed)
    row = RoomConnection.objects.all_tenants().get()
    assert (row.user_agent, row.reason, row.disconnected_at) == ("Firefox", "lost", at(10))
    assert not LiveClassEvent.objects.all_tenants().exists()  # they have their own table
    room.happen(room.event(s, "left", 10, reason="lost"))
    settings.LIVE_EVENT_DAYS = 90
    room.clock(91 * 86400)
    clear_old_events()
    assert not RoomConnection.objects.all_tenants().exists()
    assert AttendanceSession.objects.all_tenants().count() == 1  # attendance is never cleared


def test_the_class_report_is_paged_sorted_and_searched(room, make_student):
    students = [make_student() for _ in range(5)]
    came = [stay(s, 0, 100 * (n + 1)) for n, s in enumerate(students[:3])]
    room.report(*came, now=300)
    page = room.rows("?ordering=-duration&page_size=2")
    assert (page["count"], [r["duration_seconds"] for r in page["results"]]) == (5, [300, 200])
    assert [r["stays"] for r in page["results"]] == [1, 1] and page["next"]
    last = room.rows("?ordering=joined&page_size=2&page=3")["results"]
    assert last[0]["joined_at"] is None  # those who did not come are last, either way
    assert room.rows("?status=joined")["count"] == 3
    assert room.rows("?status=not_joined")["count"] == 2
    email = students[4].member.user.email
    assert [r["student_email"] for r in room.rows(f"?search={email}")["results"]] == [email]


def test_who_joined_the_course_later_was_not_absent(room, make_student):
    make_student()
    room.end(600)
    room.clock(3600)
    late = make_student()
    ids = [r["id"] for r in room.rows()["results"]]
    assert len(ids) == 1 and str(late.enrollment.public_id) not in ids


def test_the_course_report_and_the_list_of_classes(
    room, client, trainer, world, monkeypatch, make_student
):
    always, once, never = (make_student() for _ in range(3))
    room.report(stay(always, 0, 600), stay(once, 0, 60), now=600)
    room.end(600)
    second = Room(client, trainer, world, monkeypatch)
    second.report(stay(always, 0, 500), now=500)
    second.end(600)
    third = Room(client, trainer, world, monkeypatch)  # still running: not counted
    third.report(stay(never, 0, 100), now=100)

    url = f"/api/v1/courses/{world.course.public_id}/attendance/"
    data = trainer.get(f"{url}?ordering=-duration").json()
    seen = [(r["present"], r["left_early"], r["missed"]) for r in data["results"]]
    assert seen == [(2, 0, 0), (1, 0, 1), (0, 0, 2)] or seen == [(2, 0, 0), (0, 1, 1), (0, 0, 2)]
    assert data["results"][0]["duration_seconds"] == 1200
    assert data["results"][2]["last_joined_at"] is None

    ended = trainer.get("/api/v1/live-classes/?status=ended&ended_within=7").json()
    assert ended["count"] == 2
    assert ended["results"][0]["attended_count"] == 1
    assert ended["results"][0]["present_count"] == 1
    room.clock(8 * 86400)
    assert trainer.get("/api/v1/live-classes/?ended_within=7").json()["count"] == 0


def test_who_may_read_attendance(room, student, api_for, academy, make_academy, world):
    room.report(stay(student, 0, 60), now=60)
    stays = f"{room.url}/attendance/{student.enrollment.public_id}/stays/"
    paths = (
        f"{room.url}/attendance/",
        stays,
        f"/api/v1/courses/{world.course.public_id}/attendance/",
    )
    admin, other = api_for(academy, "academy_admin"), api_for(academy, "trainer")
    elsewhere = api_for(make_academy(2), "academy_admin")
    for path in paths:
        assert admin.get(path).json()["count"] == 1
        assert student.get(path).status_code == 403
        assert api_for(academy, "staff").get(path).status_code == 403
        assert other.get(path).status_code == 404  # does not teach this course
        assert elsewhere.get(path).status_code == 404


def test_reports_do_not_slow_down(room, make_student, world):
    paths = (f"{room.url}/attendance/", f"/api/v1/courses/{world.course.public_id}/attendance/")

    def count(call):
        with CaptureQueriesContext(connection) as seen:
            call()
        return len(seen)

    def read():
        return [count(lambda p=p: room.trainer.get(p)) for p in paths]

    here = [stay(make_student(), 0, 10)]
    room.report(*here, now=10)
    here = [{**s, "seen": 40, "seconds": 40} for s in here]
    few, one = read(), count(lambda: room.report(*here, now=40))
    here += [stay(make_student(), 0, 10) for _ in range(6)]
    room.report(*here, now=50)
    here = [{**s, "seen": 60, "seconds": 60} for s in here]
    assert count(lambda: room.report(*here, now=60)) <= one
    assert read() == few
