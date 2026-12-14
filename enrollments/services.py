from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from django.utils.formats import date_format

from common.background import run_in_background
from common.dates import add_months
from common.exceptions import BusinessError
from common.tasks import send_email
from courses.models import Course
from enrollments.models import Enrollment, EnrollmentLog, Payment, StudentPlan
from rbac.models import Membership, Role

Status = Enrollment.Status


def _day(value) -> str:
    return date_format(timezone.localtime(value), "j M Y") if value else ""


def _log(enrollment, action, *, actor, reason="", old="", new="") -> None:
    EnrollmentLog.objects.create(
        academy_id=enrollment.academy_id,
        enrollment=enrollment,
        action=action,
        reason=reason,
        old_value=old,
        new_value=new,
        by_user=actor,
    )


def _lock(enrollment: Enrollment) -> Enrollment:
    return (
        Enrollment.objects.select_for_update(of=("self",))
        .select_related("plan", "course", "student__user", "academy")
        .get(pk=enrollment.pk)
    )


def _take_payment(enrollment, plan: StudentPlan, *, actor, method: str, reference: str) -> None:
    """The amount always comes from the plan, never from the browser."""
    if not plan.price:
        return
    if not (method and reference.strip()):
        raise BusinessError("Enter how it was paid and the receipt reference.")
    Payment.objects.create(
        academy_id=enrollment.academy_id,
        enrollment=enrollment,
        amount=plan.price,
        currency=enrollment.academy.currency,
        method=method,
        reference=reference.strip(),
        recorded_by=actor,
    )


@transaction.atomic
def enroll(
    academy, *, actor, student: Membership, course: Course, plan: StudentPlan,
    method: str = "", reference: str = "", reason: str = "",
) -> Enrollment:  # fmt: skip
    """W11, manual: staff enrols a student after an offline payment, or on a free plan."""
    # Lock the student so two clicks cannot enrol them twice.
    student = (
        Membership.objects.select_for_update(of=("self",))
        .select_related("role", "user")
        .get(pk=student.pk)
    )
    if student.role.base_type != Role.BaseType.STUDENT:
        raise BusinessError("Only students can be enrolled.")
    if student.status == Membership.Status.SUSPENDED:
        raise BusinessError("This student is suspended.")
    if course.status != Course.Status.PUBLISHED:
        raise BusinessError("Publish the course before enrolling students.")
    if plan.course_id != course.pk or not plan.is_active:
        raise BusinessError("This plan is not available for the course.")
    if Enrollment.objects.filter(
        student=student, course=course, status__in=Enrollment.OPEN
    ).exists():
        raise BusinessError("This student is already enrolled in the course.")
    now = timezone.now()
    enrollment = Enrollment.objects.create(
        academy=academy,
        student=student,
        course=course,
        plan=plan,
        starts_at=now,
        access_expires_at=add_months(now, course.access_months),
        subscription_valid_until=add_months(now, plan.months) if plan.months else None,
    )
    _take_payment(enrollment, plan, actor=actor, method=method, reference=reference)
    _log(enrollment, "enrolled", actor=actor, reason=reason, new=plan.name)
    to, name = student.user.email, student.user.get_short_name()
    transaction.on_commit(
        lambda: run_in_background(
            send_email,
            to,
            f"You are enrolled in {course.title}",
            f"Welcome to {course.title}",
            f"Hi {name},\n\n{academy.name} has enrolled you in {course.title}. "
            f"Your access runs until {_day(enrollment.access_expires_at)}.",
        )
    )
    return enrollment


@transaction.atomic
def extend(enrollment: Enrollment, days: int, *, actor, reason: str) -> Enrollment:
    e = _lock(enrollment)
    if e.status not in (Status.ACTIVE, Status.EXPIRED):
        raise BusinessError("Only an active or expired enrolment can be extended.")
    if e.status == Status.EXPIRED:
        _check_not_enrolled_again(e)
    old = e.access_expires_at
    e.access_expires_at = max(old, timezone.now()) + timedelta(days=days)
    e.status = Status.ACTIVE
    e.save()
    _log(e, "extended", actor=actor, reason=reason, old=_day(old), new=_day(e.access_expires_at))
    return e


def _check_not_enrolled_again(e: Enrollment) -> None:
    if Enrollment.objects.filter(
        student_id=e.student_id, course_id=e.course_id, status__in=Enrollment.OPEN
    ).exists():
        raise BusinessError("This student already has a newer enrolment in the course.")


@transaction.atomic
def freeze(enrollment: Enrollment, *, actor, reason: str) -> Enrollment:
    e = _lock(enrollment)
    if e.status != Status.ACTIVE:
        raise BusinessError("Only an active enrolment can be frozen.")
    e.status, e.frozen_at = Status.FROZEN, timezone.now()
    e.save()
    _log(e, "frozen", actor=actor, reason=reason)
    return e


@transaction.atomic
def unfreeze(enrollment: Enrollment, *, actor, reason: str) -> Enrollment:
    """Back to active. The frozen time is added to the access window."""
    e = _lock(enrollment)
    if e.status != Status.FROZEN:
        raise BusinessError("This enrolment is not frozen.")
    paused = timezone.now() - e.frozen_at
    old = e.access_expires_at
    e.access_expires_at += paused
    if e.subscription_valid_until:
        e.subscription_valid_until += paused
    e.status, e.frozen_at = Status.ACTIVE, None
    e.save()
    _log(e, "unfrozen", actor=actor, reason=reason, old=_day(old), new=_day(e.access_expires_at))
    return e


@transaction.atomic
def revoke(enrollment: Enrollment, *, actor, reason: str) -> Enrollment:
    e = _lock(enrollment)
    if e.status not in Enrollment.OPEN:
        raise BusinessError("This enrolment has already ended.")
    e.status = Status.REVOKED
    e.save()
    _log(e, "revoked", actor=actor, reason=reason)
    return e


@transaction.atomic
def renew(
    enrollment: Enrollment, *, actor, method: str = "", reference: str = "", reason: str = ""
) -> Enrollment:
    """Take the next payment. Adds a paid period, and reopens expired access."""
    e = _lock(enrollment)
    if e.status not in (Status.ACTIVE, Status.EXPIRED):
        raise BusinessError("Only an active or expired enrolment can be renewed.")
    now = timezone.now()
    if e.status == Status.ACTIVE and not e.plan.months:
        raise BusinessError("This plan is paid once. Extend the access instead.")
    if e.status == Status.EXPIRED:
        _check_not_enrolled_again(e)
        e.status = Status.ACTIVE
        e.access_expires_at = add_months(now, e.course.access_months)
    old = e.subscription_valid_until
    if e.plan.months:
        e.subscription_valid_until = add_months(max(old or now, now), e.plan.months)
    e.save()
    _take_payment(e, e.plan, actor=actor, method=method, reference=reference)
    new = e.subscription_valid_until or e.access_expires_at
    _log(e, "renewed", actor=actor, reason=reason, old=_day(old), new=_day(new))
    return e


def expire_enrollments() -> int:
    """Daily job: close enrolments whose access window has ended. Safe to re-run."""
    due = Enrollment.objects.all_tenants().filter(
        status=Status.ACTIVE, access_expires_at__lte=timezone.now()
    )
    return due.update(status=Status.EXPIRED, updated_at=timezone.now())
