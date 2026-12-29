"""Recording on our own server: start, stop, the recorder's calls and who may watch."""

import json
import time
import urllib.error
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from common.models import AuditLog
from courses.models import Material
from live import native
from live.models import LiveClass
from liveclass.models import ClassRecording, RecordingJob

VIDEO = b"\x00\x00\x00\x18ftypisom" + b"v" * 5000


@pytest.fixture
def service(monkeypatch):
    """Stands in for the realtime service. Set `answer` to make it fail."""

    class Service:
        answer = None
        calls = []

        def tell(self, path, data):
            self.calls.append((path.split("/")[-1], data["recording"]))
            if self.answer:
                raise self.answer

    s = Service()
    s.calls = []
    monkeypatch.setattr(native, "_tell_service", lambda path, data: _tell(s, path, data))
    return s


def _tell(service, path, data):
    if "recording" in path:
        service.tell(path, data)


@pytest.fixture
def running(trainer, world):
    def make(**extra):
        res = trainer.post(
            "/api/v1/live-classes/",
            {
                "topic": str(world.topics[0].public_id),
                "title": "Recorded",
                "scheduled_at": timezone.now().isoformat(),
                **extra,
            },
            format="json",
        )
        url = f"/api/v1/live-classes/{res.json()['id']}"
        assert trainer.post(f"{url}/start/").status_code == 200
        return url

    return make


@pytest.fixture
def recorder(client):
    def send(recording, step, data, status=200, secret=None):
        path = f"/api/v1/internal/live/recordings/{recording}/{step}/"
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        stamp = str(int(time.time()))
        signature = native.sign("POST", path, body, stamp)
        headers = {"X-Live-Timestamp": stamp, "X-Live-Signature": secret or signature}
        res = client.post(path, body, content_type="application/json", headers=headers)
        assert res.status_code == status, res.content
        return res.json() if status == 200 else None

    return send


def now():
    return timezone.now().isoformat()


def deliver(recorder, recording, video=VIDEO):
    assert recorder(recording, "begin", {"attempt": 1, "stopped_at": now()}) == {"ready": False}
    recorder(recording, "file", {"size": len(video), "duration_seconds": 61})
    recorder(recording, "file/0", video[:3000])
    return recorder(recording, "file/3000", video[3000:])


def test_from_start_to_playback(
    trainer, running, service, recorder, make_student, tenant, academy, settings, tmp_path
):
    settings.MEDIA_ROOT = tmp_path
    student = make_student()
    url = running()
    res = trainer.post(f"{url}/recordings/start/")
    assert res.status_code == 201 and res.json()["status"] == "recording"
    recording = res.json()["id"]
    assert trainer.post(f"{url}/recordings/start/").json()["id"] == recording  # a double click
    assert service.calls == [("start", recording)]

    playback = f"/api/v1/recordings/{recording}/playback/"
    assert trainer.get(playback).status_code == 404
    res = trainer.post(f"{url}/recordings/stop/")
    assert res.json()["status"] == "processing" and res.json()["stopped_at"]
    assert trainer.post(f"{url}/recordings/stop/").status_code == 409

    assert deliver(recorder, recording) == {"received": len(VIDEO), "ready": True}
    # Repeats after a lost answer change nothing.
    assert recorder(recording, "file/3000", VIDEO[3000:])["ready"]
    assert recorder(recording, "begin", {"attempt": 1, "stopped_at": now()}) == {"ready": True}

    row = trainer.get(f"{url}/recordings/").json()["results"][0]
    assert (row["status"], row["duration_seconds"], row["file_size"]) == ("ready", 61, len(VIDEO))
    assert trainer.get(f"{url}/").json()["recording"]["title"] == "Recorded (Recording)"
    for person in (trainer, student):
        link = person.get(playback).json()["link"]
        assert b"".join(person.get(link).streaming_content) == VIDEO
    learn = url.replace("/live-classes/", "/learn/live-classes/")
    assert student.get(f"{learn}/").json()["recording"]
    with tenant(academy):
        assert Material.objects.filter(title__startswith="Recorded").count() == 1
        assert RecordingJob.objects.get().status == "done"
        actions = set(AuditLog.objects.values_list("action", flat=True))
        assert {"live_class.recording_began", "live_class.recording_ended"} <= actions


def test_who_can_record_and_watch(
    trainer,
    running,
    service,
    recorder,
    make_student,
    make_academy,
    api_for,
    tmp_path,
    settings,
    world,
):
    settings.MEDIA_ROOT = tmp_path
    url = running(topic=str(world.topics[-1].public_id))  # a lesson that is still locked
    outsider = make_academy(2)
    stranger = api_for(outsider)
    student = make_student()
    for api, code in ((student, 403), (stranger, 404)):
        assert api.post(f"{url}/recordings/start/").status_code == code
        assert api.post(f"{url}/recordings/stop/").status_code == code
    assert service.calls == []
    recording = trainer.post(f"{url}/recordings/start/").json()["id"]
    deliver(recorder, recording)
    playback = f"/api/v1/recordings/{recording}/playback/"
    assert stranger.get(playback).status_code == 404
    assert student.get(playback).status_code == 403
    assert trainer.get(playback).status_code == 200


def test_it_can_be_refused(trainer, running, service, settings, tenant, academy):
    url = running(recording_enabled=False)
    assert "turned off" in trainer.post(f"{url}/recordings/start/").json()["error"]["message"]
    url = running()
    service.answer = urllib.error.HTTPError("", 409, "", {}, None)
    assert "Join" in trainer.post(f"{url}/recordings/start/").json()["error"]["message"]
    service.answer = urllib.error.HTTPError("", 404, "", {}, None)
    assert "Restart it" in trainer.post(f"{url}/recordings/start/").json()["error"]["message"]
    service.answer = OSError("down")
    service.calls.clear()
    res = trainer.post(f"{url}/recordings/start/")
    assert "nothing is being recorded" in res.json()["error"]["message"]
    with tenant(academy):
        assert not ClassRecording.objects.exists()
    service.answer = None
    assert trainer.post(f"{url}/recordings/start/").status_code == 201
    service.answer = OSError("down")
    assert trainer.post(f"{url}/recordings/stop/").status_code == 409
    row = trainer.get(f"{url}/recordings/").json()["results"][0]
    assert row["status"] == "recording"  # it may still be going on, and the teacher was told
    trainer.post(f"{url}/end/")
    row = trainer.get(f"{url}/recordings/").json()["results"][0]
    assert row["status"] == "processing" and row["stopped_at"]
    assert trainer.post(f"{url}/recordings/start/").status_code == 409


def test_one_that_was_lost_does_not_block_the_next(trainer, running, service, tenant, academy):
    url = running()
    first = trainer.post(f"{url}/recordings/start/").json()["id"]
    with tenant(academy):
        ClassRecording.objects.update(started_at=timezone.now() - timezone.timedelta(minutes=5))
    second = trainer.post(f"{url}/recordings/start/").json()["id"]
    assert first != second
    assert service.calls == [("start", first), ("stop", first), ("start", second)]
    rows = trainer.get(f"{url}/recordings/").json()["results"]
    assert [(r["id"], r["status"]) for r in rows] == [
        (second, "recording"), (first, "processing"),
    ]  # fmt: skip


def test_failures_are_kept_and_shown(
    trainer, running, service, recorder, monkeypatch, tenant, academy
):
    url = running()
    recording = trainer.post(f"{url}/recordings/start/").json()["id"]
    recorder(recording, "begin", {"attempt": 1, "stopped_at": now()})
    recorder(recording, "failed", {"attempt": 1, "error": "Broken.", "final": False})
    status = lambda: trainer.get(f"{url}/recordings/").json()["results"][0]  # noqa: E731
    assert status()["status"] == "processing"
    recorder(recording, "begin", {"attempt": 2, "stopped_at": now()})
    recorder(recording, "failed", {"attempt": 2, "error": "Broken.", "final": True})
    assert (status()["status"], status()["error"]) == ("failed", "Broken.")
    # No storage left: the recorder is told not to try again, and the teacher sees why.
    recorder(recording, "begin", {"attempt": 3, "stopped_at": now()})
    recorder(recording, "file", {"size": 5 * 1024**4, "duration_seconds": 5}, status=400)
    assert status()["status"] == "failed" and "too large" in status()["error"]
    with tenant(academy):
        jobs = list(RecordingJob.objects.order_by("attempt").values_list("status", flat=True))
        assert jobs == ["failed"] * 3
        assert LiveClass.objects.get().recording is None


def test_only_the_recorder_can_deliver(trainer, running, service, recorder):
    url = running()
    recording = trainer.post(f"{url}/recordings/start/").json()["id"]
    good = {"attempt": 1, "stopped_at": now()}
    recorder(recording, "begin", good, status=403, secret="0" * 64)
    recorder(recording, "file/0", VIDEO, status=403, secret="0" * 64)
    recorder(uuid4(), "begin", good, status=404)
    recorder(recording, "other", good, status=404)
    for bad in ([], {}, {"attempt": "x", "stopped_at": now()}, {"attempt": 1, "stopped_at": "x"}):
        recorder(recording, "begin", bad, status=400)
    recorder(recording, "file", {"size": 0, "duration_seconds": 1}, status=400)


def test_the_list_does_not_slow_down(trainer, running, tenant, academy):
    url = running()

    def add(n):
        with tenant(academy):
            lc = LiveClass.objects.get()
            for _ in range(n):
                ClassRecording.objects.create(
                    academy=academy, live_class=lc, started_at=timezone.now(), status="failed"
                )

    def queries():
        with CaptureQueriesContext(
            connection,
        ) as seen:
            trainer.get(f"{url}/recordings/")
        return len(seen)

    add(2)
    first = queries()
    add(10)
    assert queries() == first
