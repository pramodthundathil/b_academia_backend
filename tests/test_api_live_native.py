import json
import time
from uuid import uuid4

import jwt
import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from live import native
from live.models import LiveAttendance, LiveClass
from rbac.models import Membership

RECHECK = "/api/v1/internal/live/recheck/"


@pytest.fixture
def native_class(trainer, world):
    def make(topic=0, start=True, **extra):
        res = trainer.post(
            "/api/v1/live-classes/",
            {
                "topic": str(world.topics[topic].public_id),
                "title": "Own room",
                "scheduled_at": timezone.now().isoformat(),
                **extra,
            },
            format="json",
        )
        assert res.status_code == 201, res.json()
        if start:
            started = trainer.post(f"/api/v1/live-classes/{res.json()['id']}/start/")
            assert started.status_code == 200
        return res.json()

    return make


def read(access):
    return jwt.decode(
        access["ticket"],
        "test-only-secret-for-live-rooms-0123456789",
        algorithms=["HS256"],
        audience="live-room",
    )


def recheck(client, room, members, *, secret_ok=True, path=RECHECK, at=None):
    body = json.dumps({"room": room, "members": members}).encode()
    stamp = str(int(at or time.time()))
    signature = native.sign("POST", path, body, stamp) if secret_ok else "0" * 64
    return client.post(
        RECHECK,
        body,
        content_type="application/json",
        headers={"X-Live-Timestamp": stamp, "X-Live-Signature": signature},
    )


def test_browsers_are_sent_to_the_live_servers_own_address(trainer, native_class, settings):
    join = f"/api/v1/live-classes/{native_class()['id']}/join/"
    settings.LIVE_REALTIME_PUBLIC_URL = ""
    assert trainer.post(join).json()["ws_path"] == "/rt/ws"
    settings.LIVE_REALTIME_PUBLIC_URL = "https://live.example"
    assert trainer.post(join).json()["ws_path"] == "https://live.example/rt/ws"


def test_tickets_carry_the_role_django_chose(trainer, native_class, make_student):
    student = make_student()
    lc = native_class()
    host = trainer.post(f"/api/v1/live-classes/{lc['id']}/join/", {"role": "student"})
    seen = read(host.json())
    assert (seen["role"], seen["room"]) == ("host", lc["id"])
    assert seen["sub"] == str(trainer.member.public_id)
    assert seen["exp"] - seen["iat"] == 60

    url = f"/api/v1/learn/live-classes/{lc['id']}"
    res = student.post(f"{url}/join/", {"role": "host"}, format="json")
    assert res.status_code == 200
    mine = read(res.json())
    assert mine["role"] == "student" and mine["jti"] != seen["jti"]
    # A student cannot use the host's address, and asking for a ticket is not attendance.
    assert student.post(f"/api/v1/live-classes/{lc['id']}/join/").status_code == 403
    assert not LiveAttendance.objects.all_tenants().exists()
    page = student.get(f"{url}/").json()
    assert page["page_url"].endswith(f"/live/{lc['id']}")
    assert page["app_url"].endswith(f"/app/live/{lc['id']}")


def test_no_ticket_without_access(trainer, native_class, make_student, api_for, academy):
    student = make_student()
    locked = native_class(topic=1)
    assert student.post(f"/api/v1/learn/live-classes/{locked['id']}/join/").status_code == 403
    outsider = api_for(academy, "student")
    assert outsider.post(f"/api/v1/learn/live-classes/{locked['id']}/join/").status_code == 403
    waiting = native_class(start=False)
    assert student.post(f"/api/v1/learn/live-classes/{waiting['id']}/join/").status_code == 409
    assert trainer.post(f"/api/v1/live-classes/{waiting['id']}/join/").status_code == 409


def test_off_without_a_secret(trainer, native_class, settings):
    settings.LIVE_REALTIME_SECRET = ""
    lc = native_class()  # it can still be planned
    assert trainer.post(f"/api/v1/live-classes/{lc['id']}/join/").status_code == 409


def test_recheck_removes_people_who_lost_access(
    client, trainer, native_class, make_student, make_academy, api_for
):
    keeps, loses = make_student(), make_student()
    stranger = api_for(make_academy("Other academy"), "trainer")
    lc = native_class()

    def member(who, role):
        return {"id": str(who.member.public_id), "role": role}

    inside = [member(trainer, "host"), member(keeps, "student"), member(loses, "student")]
    answer = recheck(client, lc["id"], inside).json()
    assert (answer["open"], answer["remove"]) == (True, [])

    Membership.objects.all_tenants().filter(pk=loses.member.pk).update(status="suspended")
    cheats = [member(keeps, "host"), member(stranger, "host")]
    gone = recheck(client, lc["id"], [*inside, *cheats]).json()["remove"]
    assert gone == [m["id"] for m in (inside[2], *cheats)]

    LiveClass.objects.all_tenants().update(status="ended")
    assert recheck(client, lc["id"], inside).json()["open"] is False
    assert recheck(client, str(uuid4()), []).json()["open"] is False


def test_recheck_queries_do_not_grow(
    client, native_class, make_student, django_assert_max_num_queries
):
    lc = native_class()
    members = []
    for _ in range(6):
        now = timezone.now().isoformat()
        stay = {"id": str(uuid4()), "joined_at": now, "seen_at": now, "seconds": 0}
        members.append(
            {"id": str(make_student().member.public_id), "role": "student", "stay": stay}
        )
    with django_assert_max_num_queries(17):
        assert recheck(client, lc["id"], members).json()["remove"] == []


def test_recheck_needs_a_fresh_signature_for_this_address(client, native_class, settings):
    room = native_class()["id"]
    assert recheck(client, room, [], secret_ok=False).status_code == 403
    assert recheck(client, room, [], at=time.time() - 300).status_code == 403
    assert recheck(client, room, [], path="/another/").status_code == 403
    assert client.post(RECHECK, b"{}", content_type="application/json").status_code == 403
    assert recheck(client, "nonsense", []).status_code == 400
    assert recheck(client, room, [{"id": str(uuid4()), "role": "owner"}]).status_code == 400
    settings.LIVE_REALTIME_SECRET = ""
    assert recheck(client, room, []).status_code == 403


def test_ending_the_class_closes_the_room(
    trainer, native_class, monkeypatch, django_capture_on_commit_callbacks
):
    closed = []
    monkeypatch.setattr(native, "close_room", closed.append)
    lc = native_class()
    with django_capture_on_commit_callbacks(execute=True):
        assert trainer.post(f"/api/v1/live-classes/{lc['id']}/end/").status_code == 200
    assert closed == [lc["id"]]


def test_demo_command_is_for_development_only(plan, settings, capsys):
    with pytest.raises(CommandError):
        call_command("live_demo")
    settings.DEBUG = True
    call_command("live_demo")
    call_command("live_demo")
    first, second = (json.loads(line) for line in capsys.readouterr().out.splitlines())
    assert first["password"] != second["password"]
    assert first["trainer_page"] != second["trainer_page"]
    assert LiveClass.objects.all_tenants().count() == 2
