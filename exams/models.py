from datetime import timedelta

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q

from common.models import StoredFile, TenantOwnedModel

REATTEND_COOLDOWN_DAYS = 3
REATTEND_COOLDOWN = timedelta(days=REATTEND_COOLDOWN_DAYS)


class Exam(TenantOwnedModel):
    """Covers one or more lessons, and opens when the student completes all of them."""

    course = models.ForeignKey("courses.Course", on_delete=models.CASCADE, related_name="exams")
    lessons = models.ManyToManyField("courses.Lesson", related_name="exams")
    title = models.CharField(max_length=150)
    instructions = models.TextField(blank=True)  # formatted text
    duration_minutes = models.PositiveSmallIntegerField(
        default=60, validators=[MinValueValidator(1), MaxValueValidator(600)]
    )
    pass_percentage = models.PositiveSmallIntegerField(
        default=40, validators=[MaxValueValidator(100)]
    )
    max_attempts = models.PositiveSmallIntegerField(
        default=1, validators=[MinValueValidator(1), MaxValueValidator(20)]
    )
    # The student asks for a time, and a trainer agrees to it, before they can start.
    needs_approval = models.BooleanField(default=False)
    is_published = models.BooleanField(default=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [models.Index(fields=["course", "is_published", "created_at"])]

    def __str__(self):
        return self.title


class Question(TenantOwnedModel):
    PARENT = "exam"

    class Kind(models.TextChoices):
        SINGLE = "single", "One right answer"
        MULTIPLE = "multiple", "Several right answers"
        TEXT = "text", "Written answer"

    exam = models.ForeignKey(Exam, on_delete=models.CASCADE, related_name="questions")
    kind = models.CharField(max_length=8, choices=Kind.choices)
    prompt = models.TextField()  # formatted text
    options = models.JSONField(default=list, blank=True)  # ["Red", "Blue"]
    correct = models.JSONField(default=list, blank=True)  # positions in options: [1]
    marks = models.DecimalField(
        max_digits=5, decimal_places=2, default=1, validators=[MinValueValidator(0)]
    )
    negative_marks = models.DecimalField(
        max_digits=5, decimal_places=2, default=0, validators=[MinValueValidator(0)]
    )
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return f"Question {self.order + 1}"


class Attempt(TenantOwnedModel):
    """One sitting of an exam: asked for, agreed, taken and marked."""

    class Status(models.TextChoices):
        REQUESTED = "requested", "Time requested"
        APPROVED = "approved", "Time agreed"
        DECLINED = "declined", "Request declined"
        MISSED = "missed", "Missed"
        STARTED = "started", "In progress"
        SUBMITTED = "submitted", "Waiting to be marked"
        MARKED = "marked", "Marked"

    WAITING = [Status.REQUESTED, Status.APPROVED, Status.DECLINED]  # not begun
    TAKEN = [Status.STARTED, Status.SUBMITTED, Status.MARKED]  # uses up an attempt

    exam = models.ForeignKey(Exam, on_delete=models.CASCADE, related_name="attempts")
    enrollment = models.ForeignKey(
        "enrollments.Enrollment", on_delete=models.CASCADE, related_name="attempts"
    )
    status = models.CharField(max_length=10, choices=Status.choices)

    wanted_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=500, blank=True)
    is_reschedule = models.BooleanField(default=False)
    is_reattend = models.BooleanField(default=False)
    rescheduled_at = models.DateTimeField(null=True, blank=True)
    reschedule_count = models.PositiveSmallIntegerField(default=0)
    opens_at = models.DateTimeField(null=True, blank=True)
    closes_at = models.DateTimeField(null=True, blank=True)  # must be started by then
    missed_at = models.DateTimeField(null=True, blank=True)
    reply = models.CharField(max_length=500, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    reminder_sent_at = models.DateTimeField(null=True, blank=True)
    after_email_sent_at = models.DateTimeField(null=True, blank=True)

    started_at = models.DateTimeField(null=True, blank=True)
    ends_at = models.DateTimeField(null=True, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    score = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    max_score = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    marked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    marked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["exam", "enrollment"],
                condition=Q(status__in=["requested", "approved", "declined", "started"]),
                name="one_open_attempt",
            )
        ]
        indexes = [
            models.Index(fields=["exam", "status", "-created_at"]),
            models.Index(fields=["enrollment", "-created_at"]),
            models.Index(fields=["status", "ends_at"]),
            models.Index(fields=["status", "opens_at"]),
            models.Index(fields=["status", "closes_at"]),
        ]

    def __str__(self):
        return f"{self.exam_id} by {self.enrollment_id}"

    @property
    def percent(self) -> int | None:
        if self.score is None or not self.max_score:
            return None
        return int(self.score * 100 / self.max_score)

    @property
    def passed(self) -> bool | None:
        return None if self.percent is None else self.percent >= self.exam.pass_percentage


class Answer(TenantOwnedModel):
    attempt = models.ForeignKey(Attempt, on_delete=models.CASCADE, related_name="answers")
    question = models.ForeignKey(Question, on_delete=models.CASCADE, related_name="answers")
    chosen = models.JSONField(default=list, blank=True)  # positions in the question's options
    text = models.TextField(blank=True)  # formatted text
    marks = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    comment = models.TextField(max_length=2000, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["attempt", "question"], name="one_answer_per_question")
        ]

    def __str__(self):
        return f"{self.question_id} in {self.attempt_id}"


class AnswerFile(StoredFile):
    FOLDER = "answers"

    answer = models.ForeignKey(Answer, on_delete=models.CASCADE, related_name="files")


class ExamActivity(TenantOwnedModel):
    """Full activity trail for one student's journey on an exam."""

    class Action(models.TextChoices):
        REQUESTED = "requested", "Time requested"
        AUTO_APPROVED = "auto_approved", "Time auto-approved"
        APPROVED = "approved", "Request approved"
        DECLINED = "declined", "Request declined"
        CANCELLED = "cancelled", "Request cancelled"
        RESCHEDULE_REQUESTED = "reschedule_requested", "Reschedule requested"
        RESCHEDULED = "rescheduled", "Exam rescheduled"
        REMINDER_SENT = "reminder_sent", "Reminder sent"
        MISSED = "missed", "Exam missed"
        REATTEND_REQUESTED = "reattend_requested", "Reattend requested"
        REATTEND_SCHEDULED = "reattend_scheduled", "Reattend scheduled"
        REATTEND_STARTED = "reattend_started", "Reattend started"
        STARTED = "started", "Exam started"
        SUBMITTED = "submitted", "Exam submitted"
        MARKED = "marked", "Exam marked"

    exam = models.ForeignKey(Exam, on_delete=models.CASCADE, related_name="activities")
    enrollment = models.ForeignKey(
        "enrollments.Enrollment", on_delete=models.CASCADE, related_name="exam_activities"
    )
    attempt = models.ForeignKey(
        Attempt, null=True, blank=True, on_delete=models.SET_NULL, related_name="activities"
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    action = models.CharField(max_length=32, choices=Action.choices)
    note = models.CharField(max_length=500, blank=True)
    details = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["exam", "enrollment", "-created_at"]),
            models.Index(fields=["exam", "-created_at"]),
            models.Index(fields=["enrollment", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.action} on {self.exam_id} ({self.enrollment_id})"
