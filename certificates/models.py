from django.conf import settings
from django.db import models
from django.db.models import Q

from common.models import StoredFile, TenantOwnedModel


class PaperKind(models.TextChoices):
    """What an academy designs, and issues to a student."""

    CERTIFICATE = "certificate", "Certificate"
    SCORECARD = "scorecard", "Score card"


class CertificateImage(StoredFile):
    """A logo, signature, seal or picture the academy can place on its papers."""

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
    """What an academy's certificates or score cards look like. Once one is issued, its design
    never changes: saving again makes a new one, so old papers stay as they were."""

    kind = models.CharField(max_length=12, choices=PaperKind.choices, default=PaperKind.CERTIFICATE)
    layout = models.JSONField()
    images = models.ManyToManyField(CertificateImage, blank=True, related_name="designs")
    is_current = models.BooleanField(default=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["academy", "kind"],
                condition=Q(is_current=True),
                name="one_current_design_per_kind",
            )
        ]

    def __str__(self):
        return f"{self.get_kind_display()} design"


class Certificate(TenantOwnedModel):
    """A certificate or a printed score card, given by the academy to one student for one course.
    The names and marks stay as they were that day."""

    kind = models.CharField(max_length=12, choices=PaperKind.choices, default=PaperKind.CERTIFICATE)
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
    marks = models.JSONField(null=True)  # what a score card says; certificates have none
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
                fields=["enrollment", "kind"],
                condition=Q(revoked_at=None),
                name="one_valid_paper_per_kind",
            )
        ]

    def __str__(self):
        return f"{self.number} for {self.student_name}"


class PaperRequest(TenantOwnedModel):
    """A student asks for a certificate or a score card. The academy approves, which issues it."""

    class Status(models.TextChoices):
        REQUESTED = "requested", "Requested"
        APPROVED = "approved", "Approved"
        DECLINED = "declined", "Declined"

    enrollment = models.ForeignKey(
        "enrollments.Enrollment", on_delete=models.CASCADE, related_name="paper_requests"
    )
    kind = models.CharField(max_length=12, choices=PaperKind.choices)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.REQUESTED)
    note = models.CharField(max_length=500, blank=True)
    reply = models.CharField(max_length=500, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["academy", "status", "-created_at"])]
        constraints = [
            models.UniqueConstraint(
                fields=["enrollment", "kind"],
                condition=Q(status="requested"),
                name="one_open_paper_request",
            )
        ]

    def __str__(self):
        return f"{self.get_kind_display()} request {self.public_id}"
