from django.conf import settings
from django.db import models

from common.models import TenantOwnedModel, TimeStampedModel


class Announcement(TimeStampedModel):
    """A message from the platform team to academy admins."""

    subject = models.CharField(max_length=150)
    body = models.TextField()
    audience = models.CharField(max_length=120)
    recipient_count = models.PositiveIntegerField(default=0)
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return self.subject


class Notification(TenantOwnedModel):
    """An in-app notification shown in a student's or member's panel."""

    class Kind(models.TextChoices):
        LIVE_CLASS = "live_class", "Live class"
        ASSIGNMENT = "assignment", "Assignment"
        EXAM = "exam", "Exam"
        PAYMENT = "payment", "Fees and access"
        CERTIFICATE = "certificate", "Certificate"
        LEAD = "lead", "Lead"
        HR = "hr", "HR"
        GENERAL = "general", "General"

    recipient = models.ForeignKey(
        "rbac.Membership", on_delete=models.CASCADE, related_name="notifications"
    )
    kind = models.CharField(max_length=24, choices=Kind.choices, default=Kind.GENERAL)
    title = models.CharField(max_length=180)
    body = models.TextField(blank=True)
    link = models.CharField(max_length=300, blank=True)
    scheduled_at = models.DateTimeField(null=True, blank=True)
    live_class = models.ForeignKey(
        "live.LiveClass",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    read_at = models.DateTimeField(null=True, blank=True)
    emailed_at = models.DateTimeField(null=True, blank=True)  # so a retried task sends it once

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["recipient", "read_at", "-created_at"])]

    def __str__(self):
        return self.title
