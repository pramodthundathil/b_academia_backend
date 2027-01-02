from datetime import timedelta

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone

from common.models import TenantOwnedModel


class StudentPlan(TenantOwnedModel):
    """How a student pays for a course."""

    class Type(models.TextChoices):
        FREE = "free", "Free"
        ONE_TIME = "one_time", "One time"
        MONTHLY = "monthly", "Monthly"
        QUARTERLY = "quarterly", "Quarterly"
        YEARLY = "yearly", "Yearly"

    MONTHS = {"monthly": 1, "quarterly": 3, "yearly": 12}

    course = models.ForeignKey("courses.Course", on_delete=models.CASCADE, related_name="plans")
    subject = models.ForeignKey(
        "courses.Subject", null=True, blank=True, on_delete=models.CASCADE, related_name="plans"
    )
    name = models.CharField(max_length=80)
    type = models.CharField(max_length=10, choices=Type.choices)
    price = models.DecimalField(
        max_digits=12, decimal_places=2, default=0, validators=[MinValueValidator(0)]
    )
    grace_days = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["price", "id"]

    def __str__(self):
        return self.name

    @property
    def months(self) -> int | None:
        """Length of one paid period. None when the plan is paid once, or free."""
        return self.MONTHS.get(self.type)


class Enrollment(TenantOwnedModel):
    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        FROZEN = "frozen", "Frozen"
        EXPIRED = "expired", "Expired"
        REVOKED = "revoked", "Revoked"
        COMPLETED = "completed", "Completed"

    class AccessScope(models.TextChoices):
        COURSE = "course", "Course"
        SUBJECTS = "subjects", "Subjects"

    class PaymentStatus(models.TextChoices):
        FREE = "free", "Free"
        PENDING = "pending", "Pending payment"
        PARTIAL = "partial", "Partially paid"
        PAID = "paid", "Paid"
        WAIVED = "waived", "Granted without payment"

    OPEN = [Status.ACTIVE, Status.FROZEN]

    student = models.ForeignKey(
        "rbac.Membership", on_delete=models.PROTECT, related_name="enrollments"
    )
    course = models.ForeignKey(
        "courses.Course",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="enrollments",
    )
    course_title = models.CharField(max_length=150, blank=True)
    plan = models.ForeignKey(
        StudentPlan,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="enrollments",
    )
    plan_name = models.CharField(max_length=80, blank=True)
    # Holds ids, dates and decimals, which plain JSON cannot.
    scorecard_snapshot = models.JSONField(null=True, blank=True, encoder=DjangoJSONEncoder)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ACTIVE)
    access_scope = models.CharField(
        max_length=10, choices=AccessScope.choices, default=AccessScope.COURSE
    )
    payment_status = models.CharField(
        max_length=10, choices=PaymentStatus.choices, default=PaymentStatus.FREE
    )
    starts_at = models.DateTimeField()
    access_expires_at = models.DateTimeField()
    subscription_valid_until = models.DateTimeField(null=True, blank=True)
    frozen_at = models.DateTimeField(null=True, blank=True)
    gateway_order_id = models.CharField(max_length=40, null=True, unique=True)  # noqa: DJ001

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["academy", "student", "course"],
                condition=models.Q(status__in=["active", "frozen"]),
                name="one_open_enrollment_per_course",
            )
        ]
        indexes = [
            models.Index(fields=["academy", "status", "-created_at"]),
            models.Index(fields=["status", "access_expires_at"]),
        ]

    def __str__(self):
        return f"{self.student.user.full_name} in {self.course.title}"

    @property
    def has_access(self) -> bool:
        """The access rule from docs/00 W12."""
        now = timezone.now()
        if self.status != self.Status.ACTIVE or now >= self.access_expires_at:
            return False
        if self.access_scope == self.AccessScope.SUBJECTS:
            return any(sa.has_access for sa in self.subject_accesses.all())
        if self.payment_status == self.PaymentStatus.PENDING:
            return False
        if self.subscription_valid_until is None:
            return True
        grace_days = self.plan.grace_days if self.plan else 0
        return now <= self.subscription_valid_until + timedelta(days=grace_days)


class SubjectAccess(TenantOwnedModel):
    """Access and payment status for one subject inside an enrolment."""

    class PaymentStatus(models.TextChoices):
        FREE = "free", "Free"
        PENDING = "pending", "Pending payment"
        PAID = "paid", "Paid"
        WAIVED = "waived", "Granted without payment"

    enrollment = models.ForeignKey(
        Enrollment, on_delete=models.CASCADE, related_name="subject_accesses"
    )
    subject = models.ForeignKey(
        "courses.Subject", on_delete=models.CASCADE, related_name="student_accesses"
    )
    plan = models.ForeignKey(StudentPlan, on_delete=models.PROTECT, related_name="subject_accesses")
    amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=0, validators=[MinValueValidator(0)]
    )
    payment_status = models.CharField(
        max_length=10, choices=PaymentStatus.choices, default=PaymentStatus.FREE
    )
    subscription_valid_until = models.DateTimeField(null=True, blank=True)
    gateway_order_id = models.CharField(max_length=40, null=True, unique=True)  # noqa: DJ001
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    granted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["subject__order", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["enrollment", "subject"], name="one_access_per_enrollment_subject"
            )
        ]

    def __str__(self):
        return f"{self.enrollment_id} -> {self.subject.title}"

    @property
    def has_access(self) -> bool:
        now = timezone.now()
        if self.payment_status == self.PaymentStatus.PENDING:
            return False
        if self.subscription_valid_until is None:
            return True
        grace_days = self.plan.grace_days if self.plan else 0
        return now <= self.subscription_valid_until + timedelta(days=grace_days)


class EnrollmentLog(TenantOwnedModel):
    enrollment = models.ForeignKey(Enrollment, on_delete=models.CASCADE, related_name="logs")
    action = models.CharField(max_length=20)
    reason = models.CharField(max_length=300, blank=True)
    old_value = models.CharField(max_length=100, blank=True)
    new_value = models.CharField(max_length=100, blank=True)
    by_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.action} {self.enrollment_id}"


class Payment(TenantOwnedModel):
    """Money a student paid the academy (manual or via Razorpay)."""

    class Method(models.TextChoices):
        CASH = "cash", "Cash"
        UPI = "upi", "UPI"
        CARD = "card", "Card"
        BANK = "bank", "Bank transfer"
        RAZORPAY = "razorpay", "Razorpay"

    MANUAL_METHODS = [Method.CASH, Method.UPI, Method.CARD, Method.BANK]

    enrollment = models.ForeignKey(Enrollment, on_delete=models.PROTECT, related_name="payments")
    subject_access = models.ForeignKey(
        SubjectAccess, null=True, blank=True, on_delete=models.PROTECT, related_name="payments"
    )
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=3)
    method = models.CharField(max_length=10, choices=Method.choices)
    reference = models.CharField(max_length=120)
    paid_at = models.DateTimeField(default=timezone.now)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["-paid_at", "-id"]
        indexes = [models.Index(fields=["academy", "-paid_at"])]

    def __str__(self):
        return f"{self.amount} {self.reference}"
