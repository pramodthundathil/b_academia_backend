from django.conf import settings
from django.db import models
from django.utils import timezone

from common.models import TenantOwnedModel


class MaterialProgress(TenantOwnedModel):
    """One student and one recording, file or link.

    Topics, lessons and subjects have no rows of their own: whether they are complete is always
    worked out from these, so adding, hiding or reordering lessons can never leave them wrong.
    """

    enrollment = models.ForeignKey(
        "enrollments.Enrollment", on_delete=models.CASCADE, related_name="progress"
    )
    material = models.ForeignKey(
        "courses.Material", on_delete=models.CASCADE, related_name="progress"
    )
    last_seen_at = models.DateTimeField(default=timezone.now)
    completed_at = models.DateTimeField(null=True, blank=True)
    # Where to carry on from: seconds into a recording, or the page of a book.
    position = models.FloatField(default=0)
    percent = models.PositiveSmallIntegerField(default=0)  # the most watched or read so far
    # Recordings only.
    ranges = models.JSONField(default=list, blank=True)  # parts watched: [[from, to], ...]
    watched_seconds = models.FloatField(default=0)  # counts replays too
    flagged = models.BooleanField(default=False)  # claimed more time than had passed
    reading_seconds = models.PositiveIntegerField(default=0)
    bookmarked = models.BooleanField(default=False)

    class Meta:
        ordering = ["-last_seen_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["enrollment", "material"], name="one_progress_per_material"
            )
        ]
        indexes = [models.Index(fields=["enrollment", "-last_seen_at"])]

    def __str__(self):
        return f"{self.enrollment_id} on {self.material_id}"


class LessonUnlock(TenantOwnedModel):
    """A trainer opened a locked lesson for one student."""

    enrollment = models.ForeignKey(
        "enrollments.Enrollment", on_delete=models.CASCADE, related_name="unlocks"
    )
    lesson = models.ForeignKey("courses.Lesson", on_delete=models.CASCADE, related_name="+")
    reason = models.CharField(max_length=300)
    by_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["enrollment", "lesson"], name="one_unlock_per_lesson")
        ]

    def __str__(self):
        return f"{self.lesson_id} for {self.enrollment_id}"
