from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from common.models import StoredFile, TenantOwnedModel


class Assignment(TenantOwnedModel):
    """Work set for a subject. Students can open it at any time; no lesson has to come first."""

    class Answer(models.TextChoices):
        BOTH = "both", "Typed answer or files"
        TEXT = "text", "Typed answer"
        FILE = "file", "Files"

    subject = models.ForeignKey(
        "courses.Subject", on_delete=models.CASCADE, related_name="assignments"
    )
    # Only says what it is about. It never locks the assignment.
    lesson = models.ForeignKey(
        "courses.Lesson",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="assignments",
    )
    title = models.CharField(max_length=150)
    instructions = models.TextField(blank=True)  # formatted text
    answer_type = models.CharField(max_length=4, choices=Answer.choices, default=Answer.BOTH)
    max_marks = models.PositiveSmallIntegerField(
        default=100, validators=[MinValueValidator(1), MaxValueValidator(1000)]
    )
    due_at = models.DateTimeField(null=True, blank=True)
    allow_late = models.BooleanField(default=True)
    is_published = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["subject__order", "subject_id", "due_at", "id"]
        indexes = [models.Index(fields=["subject", "is_published", "due_at"])]

    def __str__(self):
        return self.title


class Submission(TenantOwnedModel):
    """One student's work on one assignment."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        SUBMITTED = "submitted", "Handed in"
        RETURNED = "returned", "Sent back"
        GRADED = "graded", "Marked"

    HANDED_IN = [Status.SUBMITTED, Status.GRADED]

    assignment = models.ForeignKey(Assignment, on_delete=models.CASCADE, related_name="submissions")
    enrollment = models.ForeignKey(
        "enrollments.Enrollment", on_delete=models.CASCADE, related_name="submissions"
    )
    text = models.TextField(blank=True)  # formatted text
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    submitted_at = models.DateTimeField(null=True, blank=True)
    is_late = models.BooleanField(default=False)
    marks = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    feedback = models.TextField(max_length=5000, blank=True)
    graded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    graded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-submitted_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["assignment", "enrollment"], name="one_submission_per_student"
            )
        ]
        indexes = [models.Index(fields=["assignment", "status", "-submitted_at"])]

    def __str__(self):
        return f"{self.assignment_id} by {self.enrollment_id}"


class SubmissionFile(StoredFile):
    FOLDER = "submissions"

    submission = models.ForeignKey(Submission, on_delete=models.CASCADE, related_name="files")
