"""Who was in a class, putting students out, limits and the list of recordings."""

import json
import time
from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from common.models import AuditLog
from live import native
from live.models import LiveClass
from live.tasks import remove_from_native_room
from liveclass.models import ClassRecording, LiveClassEvent, LiveClassParticipant
from liveclass.services import clear_old_events

RECHECK = "/api/v1/internal/live/recheck/"


@pytest.fixture
def room(trainer, world):
    """A running class. Returns its address."""

    def make(start=True, **extra):
        res = trainer.post(
            "/api/v1/live-classes/",
            {
                "topic": str(world.topics[0].public_id),
                "title": "Room",
                "scheduled_at": timezone.now().isoformat(),
                **extra,
            },
            format="json",
        )
        assert res.status_code == 201, res.json()
        url = f"/api/v1/live-classes/{res.json()['id']}"
        if start:
            assert trainer.post(f"{url}/start/").status_code == 200
        return url

    return make


@pytest.fixture
def report(client):
    """What the realtime service sends every 30 seconds. Returns who must go."""

    def send(url, *people):
        members = [{"id": member(p), "role": role} for p, role in people]
        body = json.dumps({"room": url.split("/")[-1], "members": members}).encode()
        stamp = str(int(time.time()))
        headers = {
            "X-Live-Timestamp": stamp,
            "X-Live-Signature": native.sign("POST", RECHECK, body, stamp),
        }
        res = client.post(RECHECK, body, content_type="application/json", headers=headers)
        assert res.status_code == 200
        return res.json()["remove"]

    return send


def member(api):
    return str(api.member.public_id)


def learn(url):
    return url.replace("/live-classes/", "/learn/live-classes/")


def test_the_list_holds_people_who_were_really_connected(trainer, room, make_student, report):
    student = make_student()
    url = room()
    assert student.post(f"{learn(url)}/join/").status_code == 200
    assert trainer.get(f"{url}/participants/").json()["count"] == 0  # only a ticket so far
    for _ in range(2):
        assert report(url, (trainer, "host"), (student, "student")) == []
    data = trainer.get(f"{url}/participants/").json()
    assert {(p["member"], p["role"]) for p in data["results"]} == {
        (member(trainer), "host"),
        (member(student), "student"),
    }
    assert trainer.get(f"{url}/participants/?role=host").json()["count"] == 1
    name = student.member.user.full_name
    found = trainer.get(f"{url}/participants/", {"search": name}).json()["results"]
    assert [p["name"] for p in found] == [name]
    assert trainer.delete(f"{url}/").status_code == 409  # it has a history now
    assert student.get(f"{url}/participants/").status_code == 403


def test_a_removed_student_stays_out_until_let_back(
    trainer, room, make_student, report, monkeypatch, django_capture_on_commit_callbacks
):
    told = []
    monkeypatch.setattr(native, "remove_member", lambda *who: told.append(who))
    student, other = make_student(), make_student()
    url, other_url = room(), room()
    act = f"{url}/participants/{member(student)}"

    with django_capture_on_commit_callbacks(execute=True):  # before any report about them
        res = trainer.post(f"{act}/remove/")
    assert res.status_code == 200 and res.json()["removed_at"]
    assert res.json()["removed_by"] == trainer.member.user.full_name
    assert told == [(url.split("/")[-1], member(student))]

    refused = student.post(f"{learn(url)}/join/")
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "removed_from_class")
    assert student.get(f"{learn(url)}/").json()["can_join"] is False
    assert report(url, (student, "student"), (other, "student")) == [member(student)]
    assert student.post(f"{learn(other_url)}/join/").status_code == 200  # that class only

    first = LiveClassParticipant.objects.all_tenants().get(removed_at__isnull=False).removed_at
    trainer.post(f"{act}/remove/")  # twice is fine
    assert LiveClassParticipant.objects.all_tenants().filter(removed_at=first).count() == 1

    assert trainer.post(f"{act}/let-back/").json()["removed_at"] is None
    assert student.post(f"{learn(url)}/join/").status_code == 200
    assert report(url, (student, "student")) == []
    told.clear()
    remove_from_native_room(url.split("/")[-1], member(student))  # a late job changes nothing
    assert told == []
    actions = AuditLog.objects.filter(action__startswith="live_class.student_")
    assert sorted(a.action.split("_")[-1] for a in actions) == ["back", "removed"]


def test_who_can_remove_whom(trainer, room, make_student, make_academy, api_for, academy, report):
    student = make_student()
    url = room()
    act = f"{url}/participants/{member(student)}"
    assert student.post(f"{act}/remove/").status_code == 403
    assert trainer.post(f"{act}/let-back/").status_code == 404  # never there
    # Not a student of this course: another teacher, a stranger, someone elsewhere.
    outsiders = [api_for(academy, "trainer"), api_for(academy, "student")]
    outsiders.append(api_for(make_academy(2), "student"))
    for who in (*map(member, outsiders), member(trainer), str(uuid4())):
        assert trainer.post(f"{url}/participants/{who}/remove/").status_code == 404
    # Teachers of other courses and other academies do not reach the class at all.
    for other in (outsiders[0], api_for(make_academy(3), "trainer")):
        assert other.get(f"{url}/participants/").status_code == 404
        assert other.get(f"{url}/recordings/").status_code == 404
        assert other.post(f"{act}/remove/").status_code == 404
    assert not LiveClassParticipant.objects.all_tenants().exists()
    trainer.post(f"{url}/end/")
    assert trainer.post(f"{act}/remove/").status_code == 409


def test_limits_can_be_set_per_class(trainer, room, settings):
    settings.LIVE_MAX_PARTICIPANTS = 6
    url = room(start=False, max_participants=4, recording_enabled=False)
    seen = trainer.get(f"{url}/").json()
    assert (seen["max_participants"], seen["room_limit"]) == (4, 4)
    assert seen["recording_enabled"] is False
    changed = trainer.patch(f"{url}/", {"max_participants": 50}, format="json").json()
    assert (changed["max_participants"], changed["room_limit"]) == (50, 6)
    assert changed["recording_enabled"] is False
    for wrong in (1, 102):
        res = trainer.patch(f"{url}/", {"max_participants": wrong}, format="json")
        assert "max_participants" in res.json()["error"]["details"]


def test_put_replaces_the_class(trainer, room, world):
    url = room(start=False, max_participants=4)
    when = timezone.now().isoformat()
    lesson = str(world.topics[0].lesson.public_id)
    new = {"title": "New", "lesson": lesson, "scheduled_at": when, "duration_minutes": 45}
    res = trainer.put(f"{url}/", new, format="json")
    assert res.status_code == 200, res.json()
    data = res.json()
    assert (data["title"], data["topic"], data["max_participants"]) == ("New", None, 101)
    assert trainer.put(f"{url}/", {"title": "New"}, format="json").status_code == 400


def test_recordings_are_listed_without_their_place(trainer, room, tenant, academy):
    url = room()
    with tenant(academy):
        lc = LiveClass.objects.get()
        now = timezone.now()
        ClassRecording.objects.create(
            academy=academy,
            live_class=lc,
            started_at=now,
            completed_at=now,
            status="ready",
            file_path="secret/place.mp4",
        )
    data = trainer.get(f"{url}/recordings/").json()
    assert data["count"] == 1 and data["results"][0]["status"] == "ready"
    assert "secret" not in json.dumps(data)


def test_lists_are_paged_and_do_not_slow_down(trainer, room, make_student, report, tenant, academy):
    url = room()
    report(url, (make_student(), "student"))

    def count_queries(path):
        with CaptureQueriesContext(connection) as seen:
            data = trainer.get(path).json()
        return len(seen), data

    few, _ = count_queries(f"{url}/participants/")
    for _ in range(4):
        report(url, (make_student(), "student"))
    many, data = count_queries(f"{url}/participants/?page_size=3")
    assert many <= few
    assert (data["count"], len(data["results"])) == (5, 3) and data["next"]
    with tenant(academy):
        lc = LiveClass.objects.get()
        for _ in range(4):
            ClassRecording.objects.create(
                academy=academy, live_class=lc, started_at=timezone.now(), status="failed"
            )
    recordings, data = count_queries(f"{url}/recordings/?page_size=3")
    assert recordings <= few and len(data["results"]) == 3


# --- chat and events ----------------------------------------------------------------
EVENTS = "/api/v1/internal/live/events/"


@pytest.fixture
def happen(client):
    """What the realtime service sends when something happened."""

    def send(*events, secret_ok=True):
        body = json.dumps({"events": list(events)}).encode()
        stamp = str(int(time.time()))
        signature = native.sign("POST", EVENTS, body, stamp) if secret_ok else "0" * 64
        headers = {"X-Live-Timestamp": stamp, "X-Live-Signature": signature}
        return client.post(EVENTS, body, content_type="application/json", headers=headers)

    return send


def event(url, who, kind="chat", role="student", at=None, **data):
    return {
        "id": str(uuid4()),
        "room": url.split("/")[-1],
        "type": kind,
        "member": member(who),
        "role": role,
        "at": (at or timezone.now()).isoformat(),
        "data": data or None,
    }


def test_chat_is_kept_once_and_in_order(trainer, room, make_student, happen):
    student, url = make_student(), room()
    now = timezone.now()
    messages = [
        event(url, student, at=now + timedelta(seconds=n), text=f"<b>{n}</b>") for n in range(5)
    ]
    joined = event(url, trainer, "joined", role="host")
    assert happen(joined, *messages).status_code == 200
    assert happen(*messages).status_code == 200  # sent again after a lost answer
    assert trainer.get(f"{url}/participants/").json()["count"] == 2  # at once, without a report

    data = trainer.get(f"{url}/chat/?page_size=2").json()
    assert (data["count"], [m["text"] for m in data["results"]]) == (5, ["<b>4</b>", "<b>3</b>"])
    assert data["results"][0]["name"] == student.member.user.full_name
    assert data["results"][0]["id"] == messages[4]["id"]
    older = student.get(f"{learn(url)}/chat/?before={messages[2]['id']}").json()["results"]
    assert [m["text"] for m in older] == ["<b>1</b>", "<b>0</b>"]
    assert student.get(f"{learn(url)}/chat/?before={uuid4()}").json()["count"] == 5
    assert student.get(f"{learn(url)}/chat/?before=x").status_code == 400


def test_who_can_read_chat(trainer, room, make_student, happen, api_for, academy, make_academy):
    student, removed, url = make_student(), make_student(), room()
    happen(event(url, student, text="hello"))
    trainer.post(f"{url}/participants/{member(removed)}/remove/")
    assert student.get(f"{learn(url)}/chat/").json()["count"] == 1
    assert removed.get(f"{learn(url)}/chat/").status_code == 403
    assert student.get(f"{url}/chat/").status_code == 403
    assert api_for(academy, "student").get(f"{learn(url)}/chat/").status_code == 403
    assert api_for(academy, "trainer").get(f"{url}/chat/").status_code == 404
    elsewhere = api_for(make_academy(2), "student")
    assert elsewhere.get(f"{learn(url)}/chat/").status_code == 404


def test_events_need_a_signature_and_good_content(
    trainer, room, make_student, happen, api_for, make_academy
):
    student, url = make_student(), room()
    good = event(url, student, text="hello")
    assert happen(good, secret_ok=False).status_code == 403
    for wrong in ({"type": "party"}, {"at": "soon"}, {"member": "x"}, {"role": "owner"}):
        assert happen({**good, **wrong}).status_code == 400
    stranger = api_for(make_academy(2), "student")
    unknown = event(f"/{uuid4()}", student, text="no such class")
    assert happen(event(url, stranger, text="not theirs"), unknown).status_code == 200
    assert not LiveClassEvent.objects.all_tenants().exists()


def test_chat_queries_do_not_grow(trainer, room, make_student, happen):
    url = room()

    def count():
        with CaptureQueriesContext(connection) as seen:
            assert trainer.get(f"{url}/chat/").status_code == 200
        return len(seen)

    happen(event(url, make_student(), text="one"))
    few = count()
    with CaptureQueriesContext(connection) as one:
        happen(event(url, make_student(), text="two"))
    batch = [event(url, make_student(), text=f"{n}") for n in range(5)]
    with CaptureQueriesContext(connection) as many:
        happen(*batch)
    assert count() <= few and len(many) <= len(one)


def test_old_events_are_cleared(room, make_student, happen, settings):
    settings.LIVE_EVENT_DAYS = 90
    student, url = make_student(), room()
    old = timezone.now() - timedelta(days=91)
    happen(*[event(url, student, at=old, text="old") for _ in range(3)])
    happen(event(url, student, text="new"))
    assert clear_old_events(batch=2) == 3
    assert [e.data["text"] for e in LiveClassEvent.objects.all_tenants()] == ["new"]


def test_the_timer_uses_the_servers_clock(trainer, room):
    data = trainer.post(f"{room(duration_minutes=40)}/join/").json()
    assert data["duration_minutes"] == 40
    assert data["started_at"] <= data["server_time"]
