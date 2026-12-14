"""Academies paying their invoices online."""

import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from accounting.models import Account
from common import audit
from common.exceptions import BusinessError
from common.models import AuditLog
from home_auth.models import User
from tenants import razorpay, services
from tenants.models import PlatformInvoice

logger = logging.getLogger(__name__)
PENDING, PAID = PlatformInvoice.Status.PENDING, PlatformInvoice.Status.PAID


def _paise(invoice: PlatformInvoice) -> int:
    return int(invoice.total * 100)


def start(invoice: PlatformInvoice, *, actor: User) -> dict:
    """What the payment window needs, or `paid` if this invoice turns out to be paid already."""
    if invoice.status != PENDING or not invoice.total:
        raise BusinessError("There is nothing to pay on this invoice.")
    razorpay.check_ready()
    order = invoice.gateway_order_id
    if order:
        try:
            # They may have paid and closed the window, so never take the money twice.
            if payment := razorpay.captured_payment(order):
                settle(invoice, payment, actor=actor)
                return {"paid": True}
        except razorpay.GatewayError as e:
            if e.status not in (400, 404):
                raise
            order = None  # made with other keys, such as test keys
    if not order:
        order = _new_order(invoice)
    return {
        "paid": False,
        "key": settings.RAZOR_KEY_ID,
        "script": settings.RAZOR_CHECKOUT_URL,
        "order_id": order,
        "amount": _paise(invoice),
        "currency": invoice.currency,
        "name": invoice.seller.get("name") or "B Academia",
        "description": f"Invoice {invoice.number}",
        "prefill": {"name": actor.full_name, "email": actor.email},
    }


def _new_order(invoice: PlatformInvoice) -> str:
    old = invoice.gateway_order_id
    order = razorpay.create_order(_paise(invoice), invoice.currency, invoice.number)
    # Two clicks at once: the first order is kept and both use it.
    PlatformInvoice.objects.filter(pk=invoice.pk, gateway_order_id=old).update(
        gateway_order_id=order
    )
    invoice.refresh_from_db()
    return invoice.gateway_order_id


def confirm(invoice: PlatformInvoice, *, payment_id: str, signature: str, actor: User) -> None:
    """After the payment window closes: check with Razorpay, then mark the invoice as paid."""
    order = invoice.gateway_order_id
    if not order or not razorpay.checkout_signature_ok(order, payment_id, signature):
        raise BusinessError("This payment could not be verified. Please contact B Academia.")
    payment = razorpay.captured_payment(order)
    if payment is None:
        raise BusinessError("Your payment is still being processed. Check again in a few minutes.")
    settle(invoice, payment, actor=actor)


def settle_from_webhook(payment: dict) -> None:
    order = payment.get("order_id")
    invoice = PlatformInvoice.objects.filter(gateway_order_id=order).first() if order else None
    if invoice is None:
        logger.error("Razorpay payment %s matches no invoice", payment.get("id"))
        return
    settle(invoice, payment, actor=None)


@transaction.atomic
def settle(invoice: PlatformInvoice, payment: dict, *, actor: User | None) -> None:
    """Book a captured payment once, however many times we hear about it."""
    services.lock_academy(invoice.academy)
    invoice = PlatformInvoice.objects.select_related("academy").get(pk=invoice.pk)
    reference = payment["id"]
    if invoice.status == PAID and invoice.payment_reference == reference:
        return
    enough = payment["currency"] == invoice.currency and payment["amount"] >= _paise(invoice)
    if invoice.status != PENDING or not enough:
        _flag(invoice, payment)
        return
    account, _ = Account.objects.get_or_create(name="Razorpay")
    services.mark_invoice_paid(
        invoice,
        actor=actor,
        account=account,
        paid_on=timezone.localdate(),
        reference=reference,
    )


def _flag(invoice: PlatformInvoice, payment: dict) -> None:
    """Money came in for an invoice that is already closed. Needs a refund, by a person."""
    action = "invoice.payment_needs_refund"
    log = AuditLog.objects.filter(
        action=action, object_id=str(invoice.public_id), reason=payment["id"]
    )
    if log.exists():
        return
    logger.error("Razorpay payment %s needs a refund: %s", payment["id"], invoice.number)
    audit.record(
        action,
        invoice,
        academy=invoice.academy,
        after={"amount": payment["amount"] / 100, "currency": payment["currency"]},
        reason=payment["id"],
    )
