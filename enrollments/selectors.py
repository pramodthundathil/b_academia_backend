from datetime import timedelta

from django.db.models import Sum
from django.utils import timezone

from courses.selectors import is_trainer
from enrollments.models import Enrollment, Payment
from rbac.models import Membership


def enrollments_for(membership: Membership):
    qs = Enrollment.objects.select_related("student__user", "course", "plan")
    if is_trainer(membership):
        qs = qs.filter(course__coursetrainer__trainer=membership)
    return qs


def open_enrollment(student: Membership, course_id) -> Enrollment | None:
    """The student's place in this course, if they may open it now."""
    e = (
        Enrollment.objects.filter(student=student, status="active", course__public_id=course_id)
        .exclude(course__status="draft")
        .select_related("course", "plan")
        .first()
    )
    return e if e and e.has_access else None


def payments_by(student: Membership):
    return Payment.objects.filter(enrollment__student=student).select_related("enrollment__course")


def revenue(days: int):
    since = timezone.now() - timedelta(days=days)
    return Payment.objects.filter(paid_at__gte=since).aggregate(v=Sum("amount"))["v"] or 0


def expiring(membership: Membership, days: int = 30):
    now = timezone.now()
    return (
        enrollments_for(membership)
        .filter(status="active", access_expires_at__range=(now, now + timedelta(days=days)))
        .order_by("access_expires_at")
    )
