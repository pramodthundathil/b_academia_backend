"""Recording a class on our own server: starting and stopping it, and taking in the finished video.

The realtime service writes what it forwards to disk. The recorder makes an MP4 from that and gives
it to us in pieces. It becomes an ordinary recording in the topic, so limits, links and who may
watch are the same as for an uploaded one.
"""

import urllib.error
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from common import audit
from common.background import run_in_background
from common.context import tenant_context
from common.exceptions import BusinessError
from courses import services as course_services
from courses.models import Material
from live import native
from live.models import LiveClass
from live.tasks import stop_native_recording
from liveclass.models import ClassRecording, RecordingJob
from tenants.services import check_limit

Status = ClassRecording.Status
DOUBLE_CLICK = timedelta(seconds=15)


class Unknown(Exception):
    """There is no such recording."""


class Refused(Exception):
    """The video cannot be kept, now or later. The teacher can see why."""


def recording_stopped(live_class: LiveClass, now) -> None:
    ClassRecording.objects.filter(live_class=live_class, status=Status.RECORDING).update(
        status=Status.PROCESSING, stopped_at=now, updated_at=now
    )


def start(live_class: LiveClass, *, actor) -> ClassRecording:
    if not native.enabled():
        raise BusinessError("Live rooms are not set up on this server.")
    now = timezone.now()
    with transaction.atomic():
        lc = (
            LiveClass.objects.select_for_update(of=("self",))
            .select_related("academy")
            .get(pk=live_class.pk)
        )
        if lc.status != LiveClass.Status.LIVE:
            raise BusinessError("Only a live class that is running can be recorded.")
        if not lc.recording_enabled:
            raise BusinessError("Recording is turned off for this class.")
        check_limit(lc.academy, "storage", adding=0)
        running = ClassRecording.objects.filter(live_class=lc, status=Status.RECORDING).first()
        if running and now - running.started_at < DOUBLE_CLICK:
            return running
        recording_stopped(lc, now)  # one that ended without our knowing
        recording = ClassRecording.objects.create(
            academy=lc.academy, live_class=lc, started_by=actor, started_at=now
        )
    room = str(lc.public_id)
    try:
        if running:
            native.stop_recording(room, str(running.public_id))
        native.start_recording(room, str(recording.public_id))
    except OSError as error:
        recording.delete()
        code = error.code if isinstance(error, urllib.error.HTTPError) else 0
        if code == 409:
            raise BusinessError("Join the live class first, then start recording.") from error
        if code == 404:
            raise BusinessError(
                "The live class server is an older version that cannot record. Restart it."
            ) from error
        run_in_background(stop_native_recording, room, str(recording.public_id))
        raise BusinessError(
            "Recording could not start, so nothing is being recorded. Please try again."
        ) from error
    audit.record("live_class.recording_began", lc, actor=actor, academy=lc.academy)
    return recording


def stop(live_class: LiveClass, *, actor) -> ClassRecording:
    recording = ClassRecording.objects.filter(
        live_class=live_class, status=Status.RECORDING
    ).first()
    if recording is None:
        raise BusinessError("This class is not being recorded.")
    try:
        native.stop_recording(str(live_class.public_id), str(recording.public_id))
    except OSError as error:
        raise BusinessError("Recording could not be stopped. Please try again.") from error
    recording_stopped(live_class, timezone.now())
    recording.refresh_from_db()
    audit.record("live_class.recording_ended", live_class, actor=actor, academy=live_class.academy)
    return recording


# --- calls from the recorder ---------------------------------------------------------
def _for_recorder(handle):
    """Find the recording, work inside its academy, and hold it so that calls take turns."""

    def run(recording_id, *args) -> dict:
        found = ClassRecording.objects.all_tenants().filter(public_id=recording_id)
        academy_id = found.values_list("academy_id", flat=True).first()
        if academy_id is None:
            raise Unknown
        with tenant_context(academy_id):
            try:
                with transaction.atomic():
                    recording = (
                        ClassRecording.objects.select_for_update(of=("self",))
                        .select_related(
                            "academy", "live_class__course__academy", "live_class__topic",
                            "material", "started_by",
                        )
                        .get(public_id=recording_id)
                    )  # fmt: skip
                    return handle(recording, *args)
            except ClassRecording.DoesNotExist:
                raise Unknown from None
            except BusinessError as error:  # such as no storage left in the plan
                with transaction.atomic():
                    recording = ClassRecording.objects.select_for_update().get(
                        public_id=recording_id
                    )
                    _give_up(recording, str(error))
                raise Refused from error

    return run


def _open_jobs(recording):
    return recording.jobs.filter(
        status__in=[RecordingJob.Status.QUEUED, RecordingJob.Status.RUNNING]
    )


def _give_up(recording, reason: str) -> None:
    now = timezone.now()
    _open_jobs(recording).update(status=RecordingJob.Status.FAILED, error=reason, finished_at=now)
    recording.status, recording.error, recording.completed_at = Status.FAILED, reason, now
    recording.save(update_fields=["status", "error", "completed_at", "updated_at"])


@_for_recorder
def begin(recording: ClassRecording, data: dict) -> dict:
    if recording.status == Status.READY:
        return {"ready": True}
    attempt, stopped_at = int(data["attempt"]), parse_datetime(data["stopped_at"])
    if stopped_at is None or not 0 < attempt < 100:
        raise ValueError("bad message")
    now = timezone.now()
    _open_jobs(recording).exclude(attempt=attempt).update(
        status=RecordingJob.Status.FAILED, error="Interrupted.", finished_at=now
    )
    RecordingJob.objects.update_or_create(
        recording=recording,
        attempt=attempt,
        defaults={
            "academy_id": recording.academy_id,
            "status": RecordingJob.Status.RUNNING,
            "started_at": now,
            "finished_at": None,
            "error": "",
        },
    )
    recording.status, recording.error, recording.completed_at = Status.PROCESSING, "", None
    recording.stopped_at = max(recording.started_at, stopped_at)
    recording.save(update_fields=["status", "error", "completed_at", "stopped_at", "updated_at"])
    return {"ready": False}


@_for_recorder
def failed(recording: ClassRecording, data: dict) -> dict:
    reason = str(data["error"])[:500]
    if recording.status == Status.READY:
        return {}
    if data["final"] is True:
        _give_up(recording, reason)
    else:
        _open_jobs(recording).update(
            status=RecordingJob.Status.FAILED, error=reason, finished_at=timezone.now()
        )
    return {}


@_for_recorder
def open_file(recording: ClassRecording, data: dict) -> dict:
    """Make room for the video, or say how much of it is here already."""
    size, seconds = int(data["size"]), int(data["duration_seconds"])
    if size <= 0 or seconds < 0:
        raise ValueError("bad message")
    old = recording.material
    if old and (old.ready or old.size == size):
        return _received(old)
    if old:
        old.delete()
    lc = recording.live_class
    number = lc.recordings.filter(started_at__lte=recording.started_at).count()
    recording.material = course_services.add_material(
        lc.course,
        actor=recording.started_by,
        kind=Material.Kind.RECORDING,
        title=f"{lc.title[:180]} (Recording{f' {number}' if number > 1 else ''})",
        topic=lc.topic,
        file_name="class.mp4",
        size=size,
        duration_seconds=seconds,
        is_required=False,
    )
    recording.duration_seconds = seconds
    recording.save(update_fields=["material", "duration_seconds", "updated_at"])
    return _received(recording.material)


def _received(material: Material) -> dict:
    return {"received": material.received, "ready": material.ready}


@_for_recorder
def take_piece(recording: ClassRecording, offset: int, data: bytes) -> dict:
    if recording.material is None:
        raise BusinessError("The video was deleted while it was being saved.")
    material = course_services.add_chunk(
        recording.material, offset, data, actor=recording.started_by
    )
    if material.ready and recording.status != Status.READY:
        now = timezone.now()
        recording.status, recording.completed_at, recording.error = Status.READY, now, ""
        recording.file_path, recording.file_size = material.key, material.size
        recording.save(
            update_fields=[
                "status", "completed_at", "error", "file_path", "file_size", "updated_at",
            ]
        )  # fmt: skip
        LiveClass.objects.filter(pk=recording.live_class_id).update(
            recording=material, updated_at=now
        )
        _open_jobs(recording).update(status=RecordingJob.Status.DONE, finished_at=now)
    return _received(material)


STEPS = {"begin": begin, "file": open_file, "failed": failed}
