from django.conf import settings
from django.db import models

from common.models import TimeStampedModel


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
