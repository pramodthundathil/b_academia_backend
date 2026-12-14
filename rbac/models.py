from django.conf import settings
from django.db import models

from common.models import TenantOwnedModel


class Permission(models.Model):
    codename = models.CharField(max_length=64, unique=True)
    module = models.CharField(max_length=32)
    description = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["module", "codename"]

    def __str__(self):
        return self.codename


class Role(TenantOwnedModel):
    class BaseType(models.TextChoices):
        ACADEMY_ADMIN = "academy_admin", "Academy Admin"
        STAFF = "staff", "Staff"
        TRAINER = "trainer", "Trainer"
        STUDENT = "student", "Student"
        CUSTOM = "custom", "Custom"

    name = models.CharField(max_length=80)
    base_type = models.CharField(max_length=20, choices=BaseType.choices)
    is_system = models.BooleanField(default=False)
    permissions = models.ManyToManyField(Permission, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["academy", "name"], name="role_name_per_academy")
        ]

    def __str__(self):
        return self.name


class Membership(TenantOwnedModel):
    class Status(models.TextChoices):
        INVITED = "invited", "Invited"
        ACTIVE = "active", "Active"
        SUSPENDED = "suspended", "Suspended"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="memberships"
    )
    role = models.ForeignKey(Role, on_delete=models.PROTECT)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.INVITED)
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    joined_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["academy", "user"], name="one_membership_per_academy")
        ]
        indexes = [models.Index(fields=["academy", "status", "-created_at"])]

    def __str__(self):
        return f"{self.user.email} at {self.academy.name}"


class RoleAssignmentLog(TenantOwnedModel):
    membership = models.ForeignKey(Membership, on_delete=models.CASCADE)
    old_role = models.ForeignKey(Role, null=True, on_delete=models.SET_NULL, related_name="+")
    new_role = models.ForeignKey(Role, null=True, on_delete=models.SET_NULL, related_name="+")
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )

    def __str__(self):
        return f"{self.membership_id}: {self.old_role_id} -> {self.new_role_id}"
