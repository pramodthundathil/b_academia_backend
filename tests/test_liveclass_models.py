"""The tables behind the live classroom: the rules the database itself keeps."""

from datetime import timedelta
from uuid import uuid4

import jwt
import pytest
from django.apps import apps
from django.db import IntegrityError, connection, transaction
from django.db.models import ProtectedError
from django.utils import timezone

from common.models import TenantOwnedModel
from live import native
from live.models import LiveClass
from liveclass.models import (
    AttendanceSession,
    ClassRecording,
    LiveClassEvent,
    LiveClassParticipant,
    RecordingJob,
    RoomConnection,
)

MODELS = [
    LiveClassParticipant,
    RoomConnection,
    AttendanceSession,
    LiveClassEvent,
    ClassRecording,
    RecordingJob,
]
NOW = timezone.now()


def refused(work):
    with pytest.raises(IntegrityError), transaction.atomic():
        work()


@pytest.fixture
def room(trainer, world, make_student, academy, tenant):
    """A class with one student in it, inside the academy."""
    res = trainer.post(
        "/api/v1/live-classes/",
        {
            "topic": str(world.topics[0].public_id),
            "title": "Records",
            "scheduled_at": NOW.isoformat(),
        },
        format="json",
    )
    assert res.status_code == 201, res.json()
    student = make_student().member
    with tenant(academy):
        live_class = LiveClass.objects.get(public_id=res.json()["id"])
        yield LiveClassParticipant.objects.create(
            academy=academy, live_class=live_class, membership=student, role="student"
        )


def fill(p):
    """One row in every table."""
    a, lc = p.academy, p.live_class
    RoomConnection.objects.create(academy=a, participant=p, connected_at=NOW)
    AttendanceSession.objects.create(academy=a, participant=p, joined_at=NOW, last_seen_at=NOW)
    LiveClassEvent.objects.create(
        academy=a, live_class=lc, participant=p, type="joined", occurred_at=NOW
    )
    recording = ClassRecording.objects.create(academy=a, live_class=lc, started_at=NOW)
    RecordingJob.objects.create(academy=a, recording=recording)


def test_every_table_belongs_to_an_academy():
    assert set(apps.get_app_config("liveclass").get_models()) == set(MODELS)
    assert all(issubclass(m, TenantOwnedModel) for m in MODELS)


def test_academies_never_see_each_others_records(room, make_academy, tenant):
    fill(room)
    assert [m.objects.count() for m in MODELS] == [1] * len(MODELS)
    with tenant(make_academy(2)):
        assert [m.objects.count() for m in MODELS] == [0] * len(MODELS)


def test_a_person_is_in_a_class_once(room):
    assert (room.audio_allowed, room.video_allowed) == (True, False)
    refused(
        lambda: LiveClassParticipant.objects.create(
            academy=room.academy,
            live_class=room.live_class,
            membership=room.membership,
            role="student",
        )
    )


def test_many_sessions_but_one_open(room):
    def session(**extra):
        return AttendanceSession.objects.create(
            **{
                "academy": room.academy,
                "participant": room,
                "joined_at": NOW,
                "last_seen_at": NOW,
                **extra,
            }
        )

    later = NOW + timedelta(minutes=5)
    session(last_seen_at=later, left_at=later, duration_seconds=300)
    session(last_seen_at=later, left_at=later, duration_seconds=300)
    session()
    refused(session)
    earlier = NOW - timedelta(minutes=1)
    refused(lambda: session(left_at=earlier))
    refused(lambda: session(last_seen_at=earlier, left_at=later))
    assert room.sessions.count() == 3


def test_a_report_that_arrives_twice_is_saved_once(room):
    key = uuid4()

    def save(model, **fields):
        return lambda: model.objects.create(academy=room.academy, public_id=key, **fields)

    for again in (
        save(RoomConnection, participant=room, connected_at=NOW),
        save(LiveClassEvent, live_class=room.live_class, type="chat", occurred_at=NOW),
    ):
        again()
        refused(again)


def test_a_connection_cannot_end_before_it_starts(room):
    refused(
        lambda: RoomConnection.objects.create(
            academy=room.academy,
            participant=room,
            connected_at=NOW,
            disconnected_at=NOW - timedelta(seconds=1),
        )
    )


def test_recording_rules(room):
    def record(**extra):
        return ClassRecording.objects.create(
            academy=room.academy, live_class=room.live_class, started_at=NOW, **extra
        )

    first = record()
    refused(record)  # one at a time
    refused(lambda: ClassRecording.objects.filter(pk=first.pk).update(status="ready"))
    ClassRecording.objects.filter(pk=first.pk).update(
        status="ready", file_path="recordings/a.mp4", completed_at=NOW
    )
    record()  # another after it
    record(status="failed", error="The disk is full.")
    assert room.live_class.recordings.count() == 3


def test_recording_attempts(room):
    recording = ClassRecording.objects.create(
        academy=room.academy, live_class=room.live_class, started_at=NOW
    )

    def job(**extra):
        return RecordingJob.objects.create(academy=room.academy, recording=recording, **extra)

    first = job()
    refused(lambda: job(attempt=2))  # the first is still open
    RecordingJob.objects.filter(pk=first.pk).update(status="failed", error="No sound track.")
    refused(job)
    job(attempt=2)


def test_what_deleting_does(room):
    fill(room)
    with pytest.raises(ProtectedError):  # history outlives a person's place in the academy
        room.membership.delete()
    room.live_class.delete()
    assert [m.objects.count() for m in MODELS] == [0] * len(MODELS)


def test_long_lists_use_an_index(room):
    """The planner must be able to read each long list in order, without sorting it."""
    lists = [
        LiveClassEvent.objects.filter(live_class=room.live_class),
        LiveClassEvent.objects.filter(live_class=room.live_class, type="chat"),
        RoomConnection.objects.filter(participant=room).order_by("-connected_at"),
        ClassRecording.objects.filter(status="processing").order_by("started_at"),
        RecordingJob.objects.filter(status="queued").order_by("created_at"),
    ]
    with connection.cursor() as cursor:
        for off in ("seqscan", "bitmapscan"):
            cursor.execute(f"SET LOCAL enable_{off} = off")
    for rows in lists:
        assert "Index Scan" in rows.explain(), rows.query


def test_the_class_can_lower_the_limit_but_not_raise_it(trainer, room, settings):
    lc = room.live_class
    assert (lc.recording_enabled, lc.max_participants) == (True, 101)
    lc.status, lc.started_at = LiveClass.Status.LIVE, timezone.now()
    settings.LIVE_MAX_PARTICIPANTS = 6

    def limit(people):
        lc.max_participants = people
        ticket = native.room_access(lc, trainer.member, role=native.HOST)["ticket"]
        return jwt.decode(ticket, options={"verify_signature": False})["max"]

    assert (limit(101), limit(3)) == (6, 3)
