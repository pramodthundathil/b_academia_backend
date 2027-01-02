from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from django.utils.formats import date_format

from common.dates import add_months
from common.exceptions import BusinessError
from courses.models import Course, Subject
from enrollments.models import Enrollment, EnrollmentLog, Payment, StudentPlan, SubjectAccess
from notifications import events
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


def _take_payment(
    enrollment: Enrollment,
    plan: StudentPlan,
    *,
    actor,
    method: str,
    reference: str,
    subject_access: SubjectAccess | None = None,
    amount: Decimal | None = None,
) -> Payment | None:
    """The amount always comes from the plan/subject access, never from the browser."""
    due = plan.price if amount is None else amount
    if not due:
        return None
    if method not in Payment.MANUAL_METHODS or not reference.strip():
        raise BusinessError("Enter how it was paid and the receipt reference.")
    return Payment.objects.create(
        academy_id=enrollment.academy_id,
        enrollment=enrollment,
        subject_access=subject_access,
        amount=due,
        currency=enrollment.academy.currency,
        method=method,
        reference=reference.strip(),
        recorded_by=actor,
    )


def sync_enrollment_payment_status(enrollment: Enrollment) -> None:
    if enrollment.access_scope != Enrollment.AccessScope.SUBJECTS:
        return
    statuses = list(
        SubjectAccess.objects.all_tenants()
        .filter(enrollment=enrollment)
        .values_list("payment_status", flat=True)
    )
    S = SubjectAccess.PaymentStatus
    P = Enrollment.PaymentStatus
    if not statuses or all(s == S.PENDING for s in statuses):
        summary = P.PENDING
    elif any(s == S.PENDING for s in statuses):
        summary = P.PARTIAL
    elif all(s == S.FREE for s in statuses):
        summary = P.FREE
    elif all(s == S.WAIVED for s in statuses):
        summary = P.WAIVED
    else:
        summary = P.PAID
    enrollment.payment_status = summary
    enrollment.save(update_fields=["payment_status", "updated_at"])


def tell_access(
    enrollment: Enrollment,
    *,
    subject_titles: list[str] | None = None,
    pending: bool = False,
    payments: list[Payment | None] | None = None,
    until=None,
) -> None:
    """Tell the student they can start, or that a fee is waiting. A payment is also a receipt."""
    course, academy = enrollment.course, enrollment.academy
    what = f"{', '.join(subject_titles)} in {course.title}" if subject_titles else course.title
    taken = [p for p in payments or [] if p]
    if pending:
        events.access_changed(
            enrollment,
            title=f"Complete payment for {course.title}",
            body=f"{academy.name} has added you to {what}. Pay online to unlock access.",
            link="/?all",
            button="Pay now",
        )
        return
    ends = enrollment.access_expires_at
    paid_until = until or enrollment.subscription_valid_until
    until = f"Your access runs until {_day(min(ends, paid_until) if paid_until else ends)}."
    if taken:
        total, first = sum(p.amount for p in taken), taken[0]
        events.access_changed(
            enrollment,
            title=f"Payment received: {course.title}",
            body=f"{academy.name} received {first.currency} {total:.2f} for {what} "
            f"({first.get_method_display()}, reference {first.reference}). {until}",
            link="/my-payments",
            button="My payments",
        )
    else:
        events.access_changed(
            enrollment,
            title=f"You are enrolled in {course.title}",
            body=f"{academy.name} has given you access to {what}. {until}",
        )


def _target_subjects(
    course: Course, plan: StudentPlan, subject: Subject | None, subjects: list[Subject] | None
) -> list[Subject]:
    if subject is not None and subjects:
        raise BusinessError("Choose either a single subject or a list of subjects.")
    raw = [subject] if subject is not None else list(subjects or [])
    if not raw and plan.subject_id is not None:
        raw = [plan.subject]
    unique = list(dict.fromkeys(raw))
    for item in unique:
        if item.course_id != course.pk:
            raise BusinessError("This subject is not in the course.")
        if plan.subject_id is not None and item.pk != plan.subject_id:
            raise BusinessError("This plan is only for its own subject.")
    return unique


def _resolve_mode(
    academy, plan: StudentPlan, payment_mode: str, method: str, reference: str
) -> str:
    mode = (payment_mode or "").strip()
    if not plan.price:
        return "free"
    if not mode:
        mode = "manual"
    if mode == "razorpay":
        if not academy.is_razorpay_ready:
            raise BusinessError(
                "Set up your Razorpay keys in Academy Settings before choosing online payment."
            )
        return "pending"
    if mode == "without_payment":
        return "waived"
    if mode == "manual":
        if method not in Payment.MANUAL_METHODS or not reference.strip():
            raise BusinessError("Enter how it was paid and the receipt reference.")
        return "paid"
    raise BusinessError("Choose a valid payment option.")


@transaction.atomic
def enroll(
    academy,
    *,
    actor,
    student: Membership,
    course: Course,
    plan: StudentPlan,
    subject: Subject | None = None,
    subjects: list[Subject] | None = None,
    payment_mode: str = "",
    method: str = "",
    reference: str = "",
    reason: str = "",
) -> Enrollment:
    """Enrol a student in a course or subject(s): manual, Razorpay, or without payment."""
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

    chosen = _target_subjects(course, plan, subject, subjects)
    item_status = _resolve_mode(academy, plan, payment_mode, method, reference)
    now = timezone.now()
    valid_until = add_months(now, plan.months) if plan.months and item_status != "pending" else None

    existing = (
        Enrollment.objects.select_for_update(of=("self",))
        .filter(student=student, course=course, status__in=Enrollment.OPEN)
        .first()
    )

    if not chosen:
        if existing is not None:
            raise BusinessError("This student is already enrolled in the course.")
        enrollment = Enrollment.objects.create(
            academy=academy,
            student=student,
            course=course,
            plan=plan,
            access_scope=Enrollment.AccessScope.COURSE,
            payment_status=item_status,
            starts_at=now,
            access_expires_at=add_months(now, course.access_months),
            subscription_valid_until=valid_until,
        )
        payment = None
        if item_status == "paid":
            payment = _take_payment(
                enrollment, plan, actor=actor, method=method, reference=reference
            )
        _log(enrollment, "enrolled", actor=actor, reason=reason, new=plan.name)
        tell_access(enrollment, pending=item_status == "pending", payments=[payment])
        return enrollment

    if existing is not None:
        if existing.access_scope == Enrollment.AccessScope.COURSE:
            raise BusinessError("This student is already enrolled in the full course.")
        taken = list(
            SubjectAccess.objects.filter(enrollment=existing, subject__in=chosen).values_list(
                "subject__title", flat=True
            )
        )
        if taken:
            raise BusinessError(f"This student is already enrolled in {', '.join(taken)}.")
        enrollment = existing
    else:
        enrollment = Enrollment.objects.create(
            academy=academy,
            student=student,
            course=course,
            plan=plan,
            access_scope=Enrollment.AccessScope.SUBJECTS,
            payment_status=item_status,
            starts_at=now,
            access_expires_at=add_months(now, course.access_months),
            subscription_valid_until=None,
        )

    payments = []
    for sub in chosen:
        sa = SubjectAccess.objects.create(
            academy=academy,
            enrollment=enrollment,
            subject=sub,
            plan=plan,
            amount=plan.price,
            payment_status=item_status,
            subscription_valid_until=valid_until,
            granted_by=actor if item_status != "pending" else None,
            granted_at=now if item_status != "pending" else None,
        )
        if item_status == "paid":
            payments.append(
                _take_payment(
                    enrollment,
                    plan,
                    actor=actor,
                    method=method,
                    reference=reference,
                    subject_access=sa,
                )
            )

    sync_enrollment_payment_status(enrollment)
    titles = [s.title for s in chosen]
    _log(
        enrollment,
        "subject_added" if existing else "enrolled",
        actor=actor,
        reason=reason,
        new=", ".join(titles),
    )
    tell_access(
        enrollment,
        subject_titles=titles,
        pending=item_status == "pending",
        payments=payments,
        until=valid_until,
    )
    return enrollment


def _resolve_subject_target(
    enrollment: Enrollment,
    *,
    subject_access: SubjectAccess | None = None,
    subject: Subject | None = None,
    pending_only: bool = False,
) -> SubjectAccess | None:
    if enrollment.access_scope == Enrollment.AccessScope.COURSE:
        if subject_access is not None or subject is not None:
            raise BusinessError("This enrolment grants access to the whole course.")
        return None
    qs = SubjectAccess.objects.select_for_update(of=("self",)).select_related("subject", "plan")
    qs = qs.filter(enrollment=enrollment)
    if subject_access is not None:
        sa = qs.filter(pk=subject_access.pk).first()
        if sa is None:
            raise BusinessError("This subject access does not belong to the enrolment.")
        return sa
    if subject is not None:
        sa = qs.filter(subject=subject).first()
        if sa is None:
            raise BusinessError("This student is not enrolled in that subject.")
        return sa
    candidates = list(
        qs.filter(payment_status=SubjectAccess.PaymentStatus.PENDING) if pending_only else qs
    )
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise BusinessError(
            "There are no pending subject payments on this enrolment."
            if pending_only
            else "There are no subjects on this enrolment."
        )
    raise BusinessError("Choose which subject this action applies to.")


@transaction.atomic
def record_manual_payment(
    enrollment: Enrollment,
    *,
    actor,
    method: str = "",
    reference: str = "",
    subject_access: SubjectAccess | None = None,
    subject: Subject | None = None,
    reason: str = "",
) -> Enrollment:
    """Mark a pending course or subject enrolment as paid manually and grant access."""
    e = _lock(enrollment)
    if e.status != Status.ACTIVE:
        raise BusinessError("Only an active enrolment can be paid.")
    if method not in Payment.MANUAL_METHODS or not reference.strip():
        raise BusinessError("Enter how it was paid and the receipt reference.")
    sa = _resolve_subject_target(
        e, subject_access=subject_access, subject=subject, pending_only=True
    )
    now = timezone.now()
    if sa is None:
        if e.payment_status != Enrollment.PaymentStatus.PENDING:
            raise BusinessError("This enrolment does not have a pending payment.")
        payment = _take_payment(e, e.plan, actor=actor, method=method, reference=reference)
        e.payment_status = Enrollment.PaymentStatus.PAID
        e.starts_at = now
        e.access_expires_at = add_months(now, e.course.access_months)
        e.subscription_valid_until = add_months(now, e.plan.months) if e.plan.months else None
        e.save()
        _log(e, "payment_recorded", actor=actor, reason=reason, new=reference.strip())
        tell_access(e, payments=[payment])
        return e
    if sa.payment_status != SubjectAccess.PaymentStatus.PENDING:
        raise BusinessError("This subject does not have a pending payment.")
    payment = _take_payment(
        e,
        sa.plan,
        actor=actor,
        method=method,
        reference=reference,
        subject_access=sa,
        amount=sa.amount,
    )
    sa.payment_status = SubjectAccess.PaymentStatus.PAID
    sa.granted_by = actor
    sa.granted_at = now
    sa.subscription_valid_until = add_months(now, sa.plan.months) if sa.plan.months else None
    sa.save()
    sync_enrollment_payment_status(e)
    _log(
        e,
        "payment_recorded",
        actor=actor,
        reason=reason,
        new=f"{sa.subject.title}: {reference.strip()}",
    )
    tell_access(
        e,
        subject_titles=[sa.subject.title],
        payments=[payment],
        until=sa.subscription_valid_until,
    )
    return e


@transaction.atomic
def grant_without_payment(
    enrollment: Enrollment,
    *,
    actor,
    subject_access: SubjectAccess | None = None,
    subject: Subject | None = None,
    reason: str = "",
) -> Enrollment:
    """Grant access to a pending course or subject without taking any payment."""
    e = _lock(enrollment)
    if e.status != Status.ACTIVE:
        raise BusinessError("Only an active enrolment can be granted access.")
    sa = _resolve_subject_target(
        e, subject_access=subject_access, subject=subject, pending_only=True
    )
    now = timezone.now()
    if sa is None:
        if e.payment_status != Enrollment.PaymentStatus.PENDING:
            raise BusinessError("This enrolment already has access.")
        e.payment_status = Enrollment.PaymentStatus.WAIVED
        e.starts_at = now
        e.access_expires_at = add_months(now, e.course.access_months)
        e.subscription_valid_until = add_months(now, e.plan.months) if e.plan.months else None
        e.save()
        _log(e, "access_granted", actor=actor, reason=reason, new="Without payment")
        tell_access(e)
        return e
    if sa.payment_status != SubjectAccess.PaymentStatus.PENDING:
        raise BusinessError("This subject already has access.")
    sa.payment_status = SubjectAccess.PaymentStatus.WAIVED
    sa.granted_by = actor
    sa.granted_at = now
    sa.subscription_valid_until = add_months(now, sa.plan.months) if sa.plan.months else None
    sa.save()
    sync_enrollment_payment_status(e)
    _log(
        e,
        "access_granted",
        actor=actor,
        reason=reason,
        new=f"{sa.subject.title}: Without payment",
    )
    tell_access(e, subject_titles=[sa.subject.title], until=sa.subscription_valid_until)
    return e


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
    events.access_changed(
        e,
        title=f"Access extended: {e.course.title if e.course else e.course_title}",
        body=f"You can now use this course until {_day(e.access_expires_at)}.",
    )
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
    for sa in e.subject_accesses.select_for_update().filter(subscription_valid_until__isnull=False):
        sa.subscription_valid_until += paused
        sa.save(update_fields=["subscription_valid_until", "updated_at"])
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
    enrollment: Enrollment,
    *,
    actor,
    method: str = "",
    reference: str = "",
    reason: str = "",
    subject_access: SubjectAccess | None = None,
    subject: Subject | None = None,
) -> Enrollment:
    """Take the next payment. Adds a paid period, and reopens expired access."""
    e = _lock(enrollment)
    if e.status not in (Status.ACTIVE, Status.EXPIRED):
        raise BusinessError("Only an active or expired enrolment can be renewed.")
    now = timezone.now()
    if e.access_scope == Enrollment.AccessScope.SUBJECTS:
        sa = _resolve_subject_target(e, subject_access=subject_access, subject=subject)
        if e.status == Status.ACTIVE and not sa.plan.months:
            raise BusinessError("This plan is paid once. Extend the access instead.")
        if e.status == Status.EXPIRED:
            _check_not_enrolled_again(e)
            e.status = Status.ACTIVE
            e.access_expires_at = add_months(now, e.course.access_months)
            e.save()
        old = sa.subscription_valid_until
        if sa.plan.months:
            sa.subscription_valid_until = add_months(max(old or now, now), sa.plan.months)
        if sa.payment_status == SubjectAccess.PaymentStatus.PENDING:
            sa.payment_status = SubjectAccess.PaymentStatus.PAID
            sa.granted_by = actor
            sa.granted_at = now
        sa.save()
        payment = _take_payment(
            e, sa.plan, actor=actor, method=method, reference=reference,
            subject_access=sa, amount=sa.amount,
        )  # fmt: skip
        sync_enrollment_payment_status(e)
        new = sa.subscription_valid_until or e.access_expires_at
        _log(e, "renewed", actor=actor, reason=reason, old=_day(old), new=_day(new))
        tell_access(e, subject_titles=[sa.subject.title], payments=[payment], until=new)
        return e

    if e.status == Status.ACTIVE and not e.plan.months:
        raise BusinessError("This plan is paid once. Extend the access instead.")
    if e.status == Status.EXPIRED:
        _check_not_enrolled_again(e)
        e.status = Status.ACTIVE
        e.access_expires_at = add_months(now, e.course.access_months)
    old = e.subscription_valid_until
    if e.plan.months:
        e.subscription_valid_until = add_months(max(old or now, now), e.plan.months)
    if e.payment_status == Enrollment.PaymentStatus.PENDING:
        e.payment_status = Enrollment.PaymentStatus.PAID
    e.save()
    payment = _take_payment(e, e.plan, actor=actor, method=method, reference=reference)
    new = e.subscription_valid_until or e.access_expires_at
    _log(e, "renewed", actor=actor, reason=reason, old=_day(old), new=_day(new))
    tell_access(e, payments=[payment])
    return e


def expire_enrollments() -> int:
    """Daily job: close enrolments whose access window has ended. Safe to re-run."""
    due = Enrollment.objects.all_tenants().filter(
        status=Status.ACTIVE, access_expires_at__lte=timezone.now()
    )
    return due.update(status=Status.EXPIRED, updated_at=timezone.now())
