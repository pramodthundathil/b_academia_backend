from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from common.models import TenantOwnedModel


class LiveClass(TenantOwnedModel):
    """A scheduled or running live session tied to a lesson and optionally a topic."""

    class Status(models.TextChoices):
        SCHEDULED = "scheduled", "Scheduled"
        LIVE = "live", "Live now"
        ENDED = "ended", "Ended"
        CANCELLED = "cancelled", "Cancelled"

    class Engine(models.TextChoices):
        JITSI = "jitsi", "Jitsi Meet"
        NATIVE = "native", "Academia"

    course = models.ForeignKey(
        "courses.Course", on_delete=models.CASCADE, related_name="live_classes"
    )
    lesson = models.ForeignKey(
        "courses.Lesson", on_delete=models.CASCADE, related_name="live_classes"
    )
    topic = models.ForeignKey(
        "courses.Topic",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="live_classes",
    )
    title = models.CharField(max_length=150)
    description = models.TextField(blank=True)
    scheduled_at = models.DateTimeField()
    duration_minutes = models.PositiveSmallIntegerField(
        default=60, validators=[MinValueValidator(1), MaxValueValidator(600)]
    )
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.SCHEDULED)
    host = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    engine = models.CharField(max_length=10, choices=Engine.choices, default=Engine.JITSI)
    room_name = models.CharField(max_length=120, unique=True)
    jitsi_domain = models.CharField(max_length=120, blank=True, default="")
    meeting_url = models.URLField(max_length=1000, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    recording = models.ForeignKey(
        "courses.Material",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="live_classes",
    )
    reminder_sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-scheduled_at", "-id"]
        indexes = [
            models.Index(fields=["course", "status", "-scheduled_at"]),
            models.Index(fields=["lesson", "status"]),
            models.Index(fields=["topic", "status"]),
            models.Index(fields=["status", "scheduled_at"]),
        ]

    def __str__(self):
        return self.title


class LiveAttendance(TenantOwnedModel):
    """One student's join/leave and duration record for a live class."""

    class Status(models.TextChoices):
        JOINED = "joined", "In session"
        PRESENT = "present", "Present"
        LEFT_EARLY = "left_early", "Left early"

    live_class = models.ForeignKey(LiveClass, on_delete=models.CASCADE, related_name="attendances")
    enrollment = models.ForeignKey(
        "enrollments.Enrollment", on_delete=models.CASCADE, related_name="live_attendances"
    )
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.JOINED)
    joined_at = models.DateTimeField()
    last_seen_at = models.DateTimeField()
    left_at = models.DateTimeField(null=True, blank=True)
    duration_seconds = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["-joined_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["live_class", "enrollment"], name="one_attendance_per_student"
            )
        ]
        indexes = [models.Index(fields=["live_class", "status"])]

    def __str__(self):
        return f"{self.enrollment_id} in {self.live_class_id}"
