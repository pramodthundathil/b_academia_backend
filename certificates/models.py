from django.conf import settings
from django.db import models
from django.db.models import Q

from common.models import StoredFile, TenantOwnedModel


class CertificateImage(StoredFile):
    """A logo, signature, seal or picture the academy can place on its certificate."""

    FOLDER = "certificates"

    class Kind(models.TextChoices):
        LOGO = "logo", "Logo"
        SIGNATURE = "signature", "Signature"
        SEAL = "seal", "Seal"
        BACKGROUND = "background", "Background"
        PICTURE = "picture", "Picture"

    kind = models.CharField(max_length=10, choices=Kind.choices)
    # Removed by the academy, but kept for certificates already issued with it.
    hidden = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["academy", "kind", "-created_at"])]


class CertificateDesign(TenantOwnedModel):
    """What an academy's certificates look like. Once one is issued, its design never changes:
    saving again makes a new one, so old certificates stay as they were."""

    layout = models.JSONField()
    images = models.ManyToManyField(CertificateImage, blank=True, related_name="designs")
    is_current = models.BooleanField(default=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["academy"], condition=Q(is_current=True), name="one_current_design"
            )
        ]

    def __str__(self):
        return "Certificate design"


class Certificate(TenantOwnedModel):
    """Given by the academy to one student for one course. The names stay as they were that day."""

    enrollment = models.ForeignKey(
        "enrollments.Enrollment", on_delete=models.PROTECT, related_name="certificates"
    )
    number = models.CharField(max_length=30, unique=True)
    student_name = models.CharField(max_length=150)
    course_title = models.CharField(max_length=150)
    # Empty: issued before the academy made its own design.
    design = models.ForeignKey(
        CertificateDesign, null=True, on_delete=models.PROTECT, related_name="certificates"
    )
    issued_at = models.DateTimeField()
    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoke_reason = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["-issued_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["enrollment"],
                condition=Q(revoked_at=None),
                name="one_valid_certificate",
            )
        ]

    def __str__(self):
        return f"{self.number} for {self.student_name}"
