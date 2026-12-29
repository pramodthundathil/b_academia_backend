"""What happened in a live class. The class itself is `live.LiveClass`, and each student's
attendance summary is `live.LiveAttendance`. See docs/liveclass/DATABASE_DESIGN.md.

`public_id` of a connection, session or event is chosen by the realtime service, so a report that
arrives twice cannot be saved twice.
"""

from django.conf import settings
from django.db import models
from django.db.models import F, Q

from common.models import TenantOwnedModel


class LiveClassParticipant(TenantOwnedModel):
    """One person in one class, however often they come and go. Teachers too."""

    class Role(models.TextChoices):
        HOST = "host", "Teacher"
        STUDENT = "student", "Student"

    live_class = models.ForeignKey(
        "live.LiveClass", on_delete=models.CASCADE, related_name="participants"
    )
    membership = models.ForeignKey(
        "rbac.Membership", on_delete=models.PROTECT, related_name="live_participations"
    )
    role = models.CharField(max_length=10, choices=Role.choices)
    audio_allowed = models.BooleanField(default=True)
    video_allowed = models.BooleanField(default=False)
    # Put out by a teacher, and not let in again.
    removed_at = models.DateTimeField(null=True, blank=True)
    removed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(
                fields=["live_class", "membership"], name="one_participant_per_live_class"
            )
        ]

    def __str__(self):
        return f"{self.membership_id} in {self.live_class_id}"


class RoomConnection(TenantOwnedModel):
    """One connection of one browser to the room. For support, not for attendance."""

    class Reason(models.TextChoices):
        LEFT = "left", "Left"
        LOST = "lost", "Connection lost"
        REPLACED = "replaced", "Joined from elsewhere"
        REMOVED = "removed", "Removed"
        CLASS_ENDED = "class_ended", "Class ended"
        SERVICE_STOPPED = "service_stopped", "Service stopped"

    participant = models.ForeignKey(
        LiveClassParticipant, on_delete=models.CASCADE, related_name="connections"
    )
    connected_at = models.DateTimeField()
    disconnected_at = models.DateTimeField(null=True, blank=True)
    reason = models.CharField(max_length=16, choices=Reason.choices, blank=True)
    user_agent = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-connected_at", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(disconnected_at__isnull=True)
                | Q(disconnected_at__gte=F("connected_at")),
                name="connection_ends_after_start",
            )
        ]
        indexes = [models.Index(fields=["participant", "-connected_at"])]

    def __str__(self):
        return f"{self.participant_id} from {self.connected_at}"


class AttendanceSession(TenantOwnedModel):
    """One unbroken stay in the class. A short loss of connection does not end it."""

    participant = models.ForeignKey(
        LiveClassParticipant, on_delete=models.CASCADE, related_name="sessions"
    )
    joined_at = models.DateTimeField()
    last_seen_at = models.DateTimeField()
    left_at = models.DateTimeField(null=True, blank=True)
    duration_seconds = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["joined_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["participant"],
                condition=Q(left_at__isnull=True),
                name="one_open_session_per_participant",
            ),
            models.CheckConstraint(
                condition=Q(last_seen_at__gte=F("joined_at"))
                & (Q(left_at__isnull=True) | Q(left_at__gte=F("joined_at"))),
                name="session_ends_after_start",
            ),
        ]
        indexes = [models.Index(fields=["participant", "joined_at"])]

    def __str__(self):
        return f"{self.participant_id} from {self.joined_at}"


class LiveClassEvent(TenantOwnedModel):
    """Something that happened in the room. Kept for a limited time."""

    class Type(models.TextChoices):
        JOINED = "joined", "Joined"
        LEFT = "left", "Left"
        HAND_RAISED = "hand_raised", "Raised a hand"
        HAND_LOWERED = "hand_lowered", "Lowered a hand"
        MEDIA_ALLOWED = "media_allowed", "Permission changed"
        SCREEN_STARTED = "screen_started", "Started sharing the screen"
        SCREEN_STOPPED = "screen_stopped", "Stopped sharing the screen"
        REMOVED = "removed", "Removed"
        CHAT = "chat", "Chat message"
        TIME_EXTENDED = "time_extended", "Added time"

    live_class = models.ForeignKey(
        "live.LiveClass", on_delete=models.CASCADE, related_name="events"
    )
    # Who did it. Empty when the system did.
    participant = models.ForeignKey(
        LiveClassParticipant,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="events",
    )
    type = models.CharField(max_length=20, choices=Type.choices)
    data = models.JSONField(default=dict, blank=True)
    occurred_at = models.DateTimeField()

    class Meta:
        ordering = ["occurred_at", "id"]
        indexes = [
            models.Index(fields=["live_class", "occurred_at", "id"]),
            models.Index(fields=["live_class", "type", "occurred_at"]),
            models.Index(fields=["occurred_at"]),  # to clear old ones
        ]

    def __str__(self):
        return f"{self.type} in {self.live_class_id}"


class ClassRecording(TenantOwnedModel):
    """One recording made by the server. The video is in file storage, never in the database."""

    class Status(models.TextChoices):
        RECORDING = "recording", "Recording"
        PROCESSING = "processing", "Processing"
        READY = "ready", "Ready"
        FAILED = "failed", "Failed"

    live_class = models.ForeignKey(
        "live.LiveClass", on_delete=models.CASCADE, related_name="recordings"
    )
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.RECORDING)
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    started_at = models.DateTimeField()
    stopped_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    file_path = models.CharField(max_length=300, blank=True)  # inside the storage, not on a disk
    file_size = models.PositiveBigIntegerField(default=0)
    duration_seconds = models.PositiveIntegerField(default=0)
    error = models.TextField(blank=True)
    # The finished video in the topic, which students watch.
    material = models.OneToOneField(
        "courses.Material",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="class_recording",
    )

    class Meta:
        ordering = ["-started_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["live_class"],
                condition=Q(status="recording"),
                name="one_running_recording_per_class",
            ),
            models.CheckConstraint(
                condition=~Q(status="ready") | (~Q(file_path="") & Q(completed_at__isnull=False)),
                name="ready_recording_has_a_file",
            ),
        ]
        indexes = [
            models.Index(fields=["live_class", "-started_at"]),
            models.Index(fields=["status", "started_at"]),  # to find ones that got stuck
        ]

    def __str__(self):
        return f"{self.live_class_id} {self.status}"


class RecordingJob(TenantOwnedModel):
    """One attempt to turn what was recorded into an MP4."""

    class Status(models.TextChoices):
        QUEUED = "queued", "Waiting"
        RUNNING = "running", "Running"
        DONE = "done", "Done"
        FAILED = "failed", "Failed"

    recording = models.ForeignKey(ClassRecording, on_delete=models.CASCADE, related_name="jobs")
    attempt = models.PositiveSmallIntegerField(default=1)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.QUEUED)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True)

    class Meta:
        ordering = ["recording", "attempt"]
        constraints = [
            models.UniqueConstraint(
                fields=["recording", "attempt"], name="one_job_per_recording_attempt"
            ),
            models.UniqueConstraint(
                fields=["recording"],
                condition=Q(status__in=["queued", "running"]),
                name="one_open_job_per_recording",
            ),
        ]
        indexes = [models.Index(fields=["status", "created_at"])]

    def __str__(self):
        return f"{self.recording_id} attempt {self.attempt}"
