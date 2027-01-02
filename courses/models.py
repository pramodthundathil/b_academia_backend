from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from common.models import StoredFile, TenantOwnedModel


class Category(TenantOwnedModel):
    name = models.CharField(max_length=80)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["academy", "name"], name="course_category_name")
        ]

    def __str__(self):
        return self.name


class Course(TenantOwnedModel):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PUBLISHED = "published", "Published"
        ARCHIVED = "archived", "Archived"

    title = models.CharField(max_length=150)
    description = models.TextField(max_length=5000, blank=True)
    category = models.ForeignKey(Category, null=True, blank=True, on_delete=models.SET_NULL)
    level = models.CharField(max_length=40, blank=True)
    language = models.CharField(max_length=40, default="English")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    access_months = models.PositiveSmallIntegerField(
        default=24, validators=[MinValueValidator(1), MaxValueValidator(120)]
    )
    pass_percentage = models.PositiveSmallIntegerField(
        default=40, validators=[MaxValueValidator(100)]
    )
    certificate_enabled = models.BooleanField(default=True)
    trainers = models.ManyToManyField(
        "rbac.Membership", through="CourseTrainer", related_name="courses"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["academy", "title"], name="course_title_per_academy")
        ]
        indexes = [models.Index(fields=["academy", "status", "-created_at"])]

    def __str__(self):
        return self.title


class CourseImage(StoredFile):
    """The picture shown wherever the course is listed. Without one, the apps draw a cover."""

    FOLDER = "course-images"

    course = models.OneToOneField(Course, on_delete=models.CASCADE, related_name="image")


class CourseTrainer(TenantOwnedModel):
    course = models.ForeignKey(Course, on_delete=models.CASCADE)
    trainer = models.ForeignKey("rbac.Membership", on_delete=models.CASCADE)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["course", "trainer"], name="trainer_once_per_course")
        ]

    def __str__(self):
        return f"{self.trainer_id} on {self.course_id}"


class Subject(TenantOwnedModel):
    """Students can study every subject of a course at the same time."""

    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name="subjects")
    title = models.CharField(max_length=150)
    description = models.TextField(blank=True)  # formatted text
    order = models.PositiveIntegerField(default=0)
    is_published = models.BooleanField(default=True)
    # Each lesson opens only when the one before it is complete.
    is_sequential = models.BooleanField(default=True)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return self.title


class Lesson(TenantOwnedModel):
    subject = models.ForeignKey(Subject, on_delete=models.CASCADE, related_name="lessons")
    title = models.CharField(max_length=150)
    description = models.TextField(blank=True)  # formatted text
    order = models.PositiveIntegerField(default=0)
    is_published = models.BooleanField(default=True)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return self.title


class Topic(TenantOwnedModel):
    lesson = models.ForeignKey(Lesson, on_delete=models.CASCADE, related_name="topics")
    title = models.CharField(max_length=150)
    description = models.TextField(blank=True)  # formatted text
    order = models.PositiveIntegerField(default=0)
    is_published = models.BooleanField(default=True)
    is_required = models.BooleanField(default=True)
    duration_minutes = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return self.title


class Material(TenantOwnedModel):
    """A class recording, reference file or link, on one topic or on the whole course."""

    class Kind(models.TextChoices):
        RECORDING = "recording", "Class recording"
        REFERENCE = "reference", "Reference file"
        LINK = "link", "Link"

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PUBLISHED = "published", "Published"
        ARCHIVED = "archived", "Archived"

    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name="materials")
    topic = models.ForeignKey(
        Topic, null=True, blank=True, on_delete=models.CASCADE, related_name="materials"
    )
    kind = models.CharField(max_length=10, choices=Kind.choices)
    title = models.CharField(max_length=200)
    description = models.TextField(max_length=5000, blank=True)
    # Students see only what is published. Recordings always are.
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PUBLISHED)
    # Needed to finish the topic: a recording must be watched, a file or link opened.
    is_required = models.BooleanField(default=False)
    # The recording these notes belong to, when they belong to one.
    related_video = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    duration_seconds = models.PositiveIntegerField(default=0)  # recordings; 0 is unknown
    url = models.URLField(max_length=1000, blank=True)
    file_name = models.CharField(max_length=200, blank=True)
    size = models.BigIntegerField(default=0)
    page_count = models.PositiveIntegerField(default=0)  # PDFs; 0 is unknown
    received = models.BigIntegerField(default=0)  # bytes uploaded so far
    ready = models.BooleanField(default=False)
    # Set while a new file is being uploaded to take the place of this one.
    replaces = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.CASCADE, related_name="+"
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [
            models.Index(fields=["course", "ready", "created_at"]),
            models.Index(fields=["topic", "ready", "created_at"]),
        ]

    def __str__(self):
        return self.title

    @property
    def key(self) -> str:
        return f"academy/{self.academy.public_id}/materials/{self.public_id}"


class MaterialCover(StoredFile):
    """The picture on the front of a book. Without one, its first page is the cover."""

    FOLDER = "covers"

    material = models.OneToOneField(Material, on_delete=models.CASCADE, related_name="cover")
