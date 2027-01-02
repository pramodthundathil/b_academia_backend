from datetime import timedelta

from django.db.models import DurationField, Exists, ExpressionWrapper, F, OuterRef, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from courses.models import Course, Material
from courses.selectors import courses_for, is_trainer
from enrollments.models import Enrollment, Payment, SubjectAccess
from rbac.models import Membership, Role


def enrollments_for(membership: Membership):
    qs = Enrollment.objects.select_related(
        "student__user", "course", "plan", "academy"
    ).prefetch_related("subject_accesses__subject", "subject_accesses__plan")
    if is_trainer(membership):
        qs = qs.filter(course__coursetrainer__trainer=membership)
    return qs


def enrollment_states() -> dict[str, Q]:
    return {
        "unpaid": Q(
            status=Enrollment.Status.ACTIVE,
            payment_status__in=[
                Enrollment.PaymentStatus.PENDING,
                Enrollment.PaymentStatus.PARTIAL,
            ],
        ),
    }


def _subject_accesses(enrollment: Enrollment) -> list[SubjectAccess]:
    cache = getattr(enrollment, "_prefetched_objects_cache", {})
    if "subject_accesses" in cache:
        return list(enrollment.subject_accesses.all())
    return list(enrollment.subject_accesses.select_related("subject", "plan").all())


def accessible_subject_ids(enrollment: Enrollment) -> set[int] | None:
    """None when the whole course is open; otherwise the Subject PKs the student has unlocked."""
    if not enrollment.has_access:
        return set()
    if enrollment.access_scope == Enrollment.AccessScope.COURSE:
        return None
    return {sa.subject_id for sa in _subject_accesses(enrollment) if sa.has_access}


def subject_access_map(enrollment: Enrollment) -> dict[int, SubjectAccess]:
    return {sa.subject_id: sa for sa in _subject_accesses(enrollment)}


def has_subject_access(enrollment: Enrollment, subject_id: int) -> bool:
    allowed = accessible_subject_ids(enrollment)
    return allowed is None or subject_id in allowed


def open_enrollment(student: Membership, course_id) -> Enrollment | None:
    """The student's place in this course, if they may open it now."""
    e = (
        Enrollment.objects.filter(student=student, status="active", course__public_id=course_id)
        .exclude(course__status="draft")
        .select_related("course", "plan", "academy")
        .prefetch_related("subject_accesses__subject", "subject_accesses__plan")
        .first()
    )
    return e if e and e.has_access else None


def _paid_up(now) -> Q:
    grace = ExpressionWrapper(
        Coalesce(F("plan__grace_days"), 0) * Value(timedelta(days=1), DurationField()),
        output_field=DurationField(),
    )
    lasts = Q(subscription_valid_until=None) | Q(subscription_valid_until__gte=Value(now) - grace)
    return ~Q(payment_status="pending") & lasts


def usable(enrollments):
    """Those whose published course can be opened now: `Enrollment.has_access`, in the database."""
    now = timezone.now()
    subjects = SubjectAccess.objects.filter(_paid_up(now), enrollment=OuterRef("pk"))
    by_subject = Q(access_scope=Enrollment.AccessScope.SUBJECTS)
    return enrollments.filter(
        (by_subject & Exists(subjects)) | (~by_subject & _paid_up(now)),
        status=Enrollment.Status.ACTIVE,
        access_expires_at__gt=now,
        course__status="published",
    )


def may_open(member: Membership, material: Material) -> bool:
    """Asked each time a file is sent, so losing access also closes links already given out.
    Whether the lesson is unlocked is checked when the link is made."""
    if member.role.base_type != Role.BaseType.STUDENT:
        return courses_for(member).filter(pk=material.course_id).exists()
    if material.status != Material.Status.PUBLISHED:
        return False
    enrollment = open_enrollment(member, material.course.public_id)
    if enrollment is None:
        return False
    topic = material.topic
    return topic is None or has_subject_access(enrollment, topic.lesson.subject_id)


def may_see_course(member: Membership, course: Course) -> bool:
    """Its picture, for one. A student sees it in My courses before paying and after it ends."""
    if member.role.base_type != Role.BaseType.STUDENT:
        return courses_for(member).filter(pk=course.pk).exists()
    mine = Enrollment.objects.filter(student=member, course=course)
    return mine.exclude(course__status=Course.Status.DRAFT).exists()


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
