import uuid

from django.conf import settings
from django.db import models

from common.context import current_academy_id


class TimeStampedModel(models.Model):
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class TenantManager(models.Manager):
    """Scopes every query to the current academy. With no academy set it returns nothing."""

    def get_queryset(self):
        qs = super().get_queryset()
        academy_id = current_academy_id()
        return qs.none() if academy_id is None else qs.filter(academy_id=academy_id)

    def all_tenants(self) -> models.QuerySet:
        """Unscoped. Only for Super Admin code and background tasks."""
        return super().get_queryset()


class TenantOwnedModel(TimeStampedModel):
    academy = models.ForeignKey("tenants.Academy", on_delete=models.CASCADE, related_name="+")

    objects = TenantManager()

    class Meta:
        abstract = True


class StoredFile(TenantOwnedModel):
    """A file someone attached to their work. `courses.files` writes it and sends it back."""

    FOLDER = ""

    file_name = models.CharField(max_length=200)
    size = models.BigIntegerField()

    class Meta:
        abstract = True
        ordering = ["created_at", "id"]

    def __str__(self):
        return self.file_name

    @property
    def key(self) -> str:
        return f"academy/{self.academy.public_id}/{self.FOLDER}/{self.public_id}"


class AuditLog(TimeStampedModel):
    academy = models.ForeignKey(
        "tenants.Academy", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    action = models.CharField(max_length=64)
    object_type = models.CharField(max_length=64)
    object_id = models.CharField(max_length=64)
    object_label = models.CharField(max_length=255)
    before = models.JSONField(default=dict, blank=True)
    after = models.JSONField(default=dict, blank=True)
    reason = models.TextField(blank=True)
    ip = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["-created_at", "-id"]),
            models.Index(fields=["academy", "-created_at"]),
            models.Index(fields=["action", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.action} {self.object_label}"

    @property
    def changes(self) -> list[tuple]:
        keys = list(dict.fromkeys([*self.before, *self.after]))
        return [(k, self.before.get(k), self.after.get(k)) for k in keys]
