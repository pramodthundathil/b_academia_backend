"""Students paying their academy online via Razorpay."""

import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from common import audit
from common.context import tenant_context
from common.dates import add_months
from common.exceptions import BusinessError
from common.models import AuditLog
from enrollments import services
from enrollments.models import Enrollment, Payment, SubjectAccess
from home_auth.models import User
from tenants import razorpay
from tenants.models import Academy

logger = logging.getLogger(__name__)


def _paise(amount) -> int:
    return int(amount * 100)


def _info(
    target: Enrollment | SubjectAccess,
) -> tuple[Enrollment, SubjectAccess | None, int, str, str]:
    if isinstance(target, SubjectAccess):
        e = target.enrollment
        return (
            e,
            target,
            _paise(target.amount),
            f"{e.course.title} - {target.subject.title}",
            f"sa_{target.public_id.hex[:32]}",
        )
    return (
        target,
        None,
        _paise(target.plan.price),
        target.course.title,
        f"en_{target.public_id.hex[:32]}",
    )


def _auth(academy: Academy) -> tuple[str, str]:
    return academy.razorpay_key_id, academy.razorpay_key_secret


def start(target: Enrollment | SubjectAccess, *, actor: User) -> dict:
    """What the payment window needs, or `paid` if the order is already captured."""
    e, _, paise, description, receipt = _info(target)
    if e.status != Enrollment.Status.ACTIVE or timezone.now() >= e.access_expires_at:
        raise BusinessError("This enrolment is not active.")
    if target.payment_status != "pending" or paise <= 0:
        raise BusinessError("There is nothing to pay here.")
    academy = e.academy
    if not academy.is_razorpay_ready:
        raise BusinessError("Online payment is not set up yet for this academy.")
    razorpay.check_ready(*_auth(academy))

    order = target.gateway_order_id
    if order:
        try:
            if payment := razorpay.captured_payment(order, auth=_auth(academy)):
                settle(target, payment, actor=actor)
                return {"paid": True}
        except razorpay.GatewayError as exc:
            if exc.status not in (400, 404):
                raise
            order = None
    if not order:
        order = _new_order(target, academy, paise, receipt)
    return {
        "paid": False,
        "key": academy.razorpay_key_id,
        "script": settings.RAZOR_CHECKOUT_URL,
        "order_id": order,
        "amount": paise,
        "currency": academy.currency,
        "name": academy.name,
        "description": description,
        "prefill": {"name": actor.full_name, "email": actor.email},
    }


def _new_order(
    target: Enrollment | SubjectAccess, academy: Academy, paise: int, receipt: str
) -> str:
    old = target.gateway_order_id
    order = razorpay.create_order(paise, academy.currency, receipt, auth=_auth(academy))
    model = type(target)
    model.objects.all_tenants().filter(pk=target.pk, gateway_order_id=old).update(
        gateway_order_id=order
    )
    target.refresh_from_db()
    return target.gateway_order_id


def confirm(
    target: Enrollment | SubjectAccess, *, payment_id: str, signature: str, actor: User
) -> None:
    """After Razorpay checkout finishes: verify signature, confirm capture, and grant access."""
    e, _, _, _, _ = _info(target)
    academy = e.academy
    order = target.gateway_order_id
    if not order or not razorpay.checkout_signature_ok(
        order, payment_id, signature, key_secret=academy.razorpay_key_secret
    ):
        raise BusinessError("This payment could not be verified. Please contact your academy.")
    payment = razorpay.captured_payment(order, auth=_auth(academy))
    if payment is None:
        raise BusinessError("Your payment is still being processed. Check again in a few minutes.")
    settle(target, payment, actor=actor)


def settle_from_webhook(academy: Academy, payment: dict) -> None:
    order = payment.get("order_id")
    if not order:
        return
    with tenant_context(academy.pk):
        target = (
            SubjectAccess.objects.all_tenants()
            .select_related("enrollment__academy", "enrollment__course", "subject", "plan")
            .filter(academy=academy, gateway_order_id=order)
            .first()
        )
        if target is None:
            target = (
                Enrollment.objects.all_tenants()
                .select_related("academy", "course", "plan")
                .filter(academy=academy, gateway_order_id=order)
                .first()
            )
        if target is None:
            logger.error(
                "Razorpay payment %s matches no enrolment in academy %s",
                payment.get("id"),
                academy.public_id,
            )
            return
        settle(target, payment, actor=None)


@transaction.atomic
def settle(target: Enrollment | SubjectAccess, payment: dict, *, actor: User | None) -> None:
    """Record a captured student payment once and unlock the course or specific subject."""
    e_id = target.enrollment_id if isinstance(target, SubjectAccess) else target.pk
    e = (
        Enrollment.objects.all_tenants()
        .select_for_update(of=("self",))
        .select_related("academy", "course", "plan", "student__user")
        .get(pk=e_id)
    )
    sa = None
    if isinstance(target, SubjectAccess):
        sa = (
            SubjectAccess.objects.all_tenants()
            .select_for_update(of=("self",))
            .select_related("subject", "plan")
            .get(pk=target.pk)
        )
        locked = sa
        expected_amount = sa.amount
    else:
        locked = e
        expected_amount = e.plan.price

    reference = payment["id"]
    if Payment.objects.all_tenants().filter(enrollment=e, reference=reference).exists():
        return

    enough = payment["currency"] == e.academy.currency and payment["amount"] >= _paise(
        expected_amount
    )
    if e.status != Enrollment.Status.ACTIVE or locked.payment_status != "pending" or not enough:
        _flag(locked, e, payment)
        return

    now = timezone.now()
    received = Payment.objects.create(
        academy_id=e.academy_id,
        enrollment=e,
        subject_access=sa,
        amount=expected_amount,
        currency=e.academy.currency,
        method=Payment.Method.RAZORPAY,
        reference=reference,
        recorded_by=actor,
    )

    if sa is not None:
        sa.payment_status = SubjectAccess.PaymentStatus.PAID
        sa.granted_by = actor
        sa.granted_at = now
        sa.subscription_valid_until = add_months(now, sa.plan.months) if sa.plan.months else None
        sa.save()
        services.sync_enrollment_payment_status(e)
        services._log(
            e,
            "paid",
            actor=actor,
            new=f"{sa.subject.title}: {reference}",
        )
        services.tell_access(
            e,
            subject_titles=[sa.subject.title],
            payments=[received],
            until=sa.subscription_valid_until,
        )
    else:
        e.payment_status = Enrollment.PaymentStatus.PAID
        e.starts_at = now
        e.access_expires_at = add_months(now, e.course.access_months)
        e.subscription_valid_until = add_months(now, e.plan.months) if e.plan.months else None
        e.save()
        services._log(e, "paid", actor=actor, new=reference)
        services.tell_access(e, payments=[received])


def _flag(target: Enrollment | SubjectAccess, enrollment: Enrollment, payment: dict) -> None:
    """Money came in for a closed/waived item or wrong amount. Needs manual refund."""
    action = "enrollment.payment_needs_refund"
    if AuditLog.objects.filter(
        action=action, object_id=str(target.public_id), reason=payment["id"]
    ).exists():
        return
    logger.error(
        "Razorpay student payment %s needs refund for %s",
        payment["id"],
        target.public_id,
    )
    audit.record(
        action,
        target,
        academy=enrollment.academy,
        after={"amount": payment["amount"] / 100, "currency": payment["currency"]},
        reason=payment["id"],
    )
