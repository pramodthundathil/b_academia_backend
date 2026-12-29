"""When a class ends: its time, more time, and ending by itself."""

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from common.models import AuditLog
from live import native, tasks
from live.models import LiveClass
from liveclass.duration import end_overdue_classes
from liveclass.models import LiveClassEvent
from tenants.models import UsageCounter

START = timezone.now().replace(microsecond=0)


@pytest.fixture
def clock(monkeypatch):
    def at(minutes):
        monkeypatch.setattr(timezone, "now", lambda: START + timedelta(minutes=minutes))

    at(0)
    return at


@pytest.fixture
def told(monkeypatch):
    calls = []
    monkeypatch.setattr(native, "_tell_service", lambda path, data: calls.append((path, data)))
    return calls


@pytest.fixture
def running(trainer, world, clock):
    def make(**extra):
        data = {
            "topic": str(world.topics[0].public_id),
            "title": "Timed",
            "scheduled_at": START.isoformat(),
            **extra,
        }
        res = trainer.post("/api/v1/live-classes/", data, format="json")
        url = f"/api/v1/live-classes/{res.json()['id']}"
        assert trainer.post(f"{url}/start/").status_code == 200
        return url

    return make


def get(url) -> LiveClass:
    return LiveClass.objects.all_tenants().get(public_id=url.split("/")[-1])


def millis(minutes):
    return int((START + timedelta(minutes=minutes)).timestamp() * 1000)


def test_forty_minutes_unless_chosen(trainer, running):
    url = running()
    assert trainer.get(f"{url}/").json()["duration_minutes"] == 40
    data = trainer.post(f"{url}/join/").json()
    assert data["ends_at"] == (START + timedelta(minutes=40)).isoformat().replace("+00:00", "Z")
    assert (data["extend_minutes"], data["extensions_left"]) == (10, 2)


def test_a_teacher_adds_time_twice(
    trainer, running, clock, told, django_capture_on_commit_callbacks
):
    url = running()
    clock(39)
    with django_capture_on_commit_callbacks(execute=True):
        first = trainer.post(f"{url}/extend/")
    assert first.json()["extensions_left"] == 1
    path = f"/internal/rooms/{url.split('/')[-1]}/time"
    assert told == [(path, {"end": millis(50), "extensions_left": 1})]
    assert native.recheck(url.split("/")[-1], [])["end"] == millis(50)
    clock(45)  # after the first end
    assert trainer.post(f"{url}/extend/").json()["extensions_left"] == 0
    third = trainer.post(f"{url}/extend/")
    assert third.status_code == 409
    assert "any more time" in third.json()["error"]["message"]
    assert native.recheck(url.split("/")[-1], [])["end"] == millis(60)
    assert LiveClassEvent.objects.all_tenants().filter(type="time_extended").count() == 2
    assert AuditLog.objects.filter(action="live_class.extended").count() == 2


def test_who_may_add_time(trainer, running, student, clock, api_for, academy, make_member):
    url = running()
    assert student.post(f"{url}/extend/").status_code == 403
    other = api_for(academy, make_member(academy, "trainer"))
    assert other.post(f"{url}/extend/").status_code == 404
    clock(40)
    assert trainer.post(f"{url}/extend/").status_code == 409  # too late
    assert trainer.post(f"{url}/end/").status_code == 200
    assert trainer.post(f"{url}/extend/").status_code == 409


def test_a_class_that_has_not_started_gets_no_time(trainer, world):
    data = {
        "topic": str(world.topics[0].public_id),
        "title": "T",
        "scheduled_at": START.isoformat(),
    }
    pk = trainer.post("/api/v1/live-classes/", data, format="json").json()["id"]
    assert trainer.post(f"/api/v1/live-classes/{pk}/extend/").status_code == 409


def test_the_room_is_closed_when_time_is_up(
    trainer, running, clock, told, django_capture_on_commit_callbacks
):
    url = running()
    room = url.split("/")[-1]
    clock(39.9)
    assert native.recheck(room, [])["open"] is True
    clock(40)
    with django_capture_on_commit_callbacks(execute=True):
        assert native.recheck(room, []) == {"open": False, "remove": []}
    lc = get(url)
    assert (lc.status, lc.ended_at) == ("ended", START + timedelta(minutes=40))
    assert told == [(f"/internal/rooms/{room}/close", {})]
    log = AuditLog.objects.get(action="live_class.ended")
    assert (log.actor, log.reason) == (None, "The class time was over.")


def test_forgotten_classes_end_at_their_time(trainer, running, clock, told):
    forgotten, extended, fresh = running(), running(), running(duration_minutes=600)
    trainer.post(f"{extended}/extend/")
    clock(45)
    assert end_overdue_classes() == 1
    assert [get(u).status for u in (forgotten, extended, fresh)] == ["ended", "live", "live"]
    clock(500)
    assert tasks.end_overdue_live_classes() == 1
    # The academy pays for the class, not for the hours that nobody noticed.
    assert get(extended).ended_at == START + timedelta(minutes=50)
    assert UsageCounter.objects.all_tenants().get().live_minutes == 90
    assert end_overdue_classes() == 0


def test_nobody_enters_when_time_is_up(trainer, running, student, clock, monkeypatch):
    url = running()
    asked = []
    monkeypatch.setattr(native, "run_in_background", asked.append)
    clock(41)
    for client, path in ((trainer, url), (student, url.replace("/live-", "/learn/live-"))):
        res = client.post(f"{path}/join/")
        assert (res.status_code, res.json()["error"]["message"]) == (
            409,
            "The time of this live class is over.",
        )
    assert asked == [tasks.end_overdue_live_classes] * 2


def test_the_duration_is_fixed_while_the_class_runs(trainer, running):
    url = running()
    change = {"duration_minutes": 300}
    assert trainer.patch(f"{url}/", change, format="json").status_code == 409
    same = {"title": "New name", "duration_minutes": 40}
    assert trainer.patch(f"{url}/", same, format="json").status_code == 200


def test_the_rules_come_from_settings(trainer, running, settings):
    settings.LIVE_EXTEND_MINUTES, settings.LIVE_MAX_EXTENSIONS = 5, 1
    data = trainer.post(f"{running()}/extend/").json()
    assert data["ends_at"].startswith((START + timedelta(minutes=45)).strftime("%Y-%m-%dT%H:%M"))
    assert data["extensions_left"] == 0


def test_finding_overdue_classes_does_not_look_at_the_others(running, clock):
    for _ in range(3):
        running()
    with CaptureQueriesContext(
        connection,
    ) as queries:
        assert end_overdue_classes() == 0
    assert len(queries) == 1
