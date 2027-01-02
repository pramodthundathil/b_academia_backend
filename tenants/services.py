"""Every write to academies, plans, subscriptions and platform invoices goes through here."""

import logging
from datetime import date, datetime, time, timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.formats import date_format

from accounting import services as accounting
from common import audit
from common.background import run_in_background
from common.context import tenant_context
from common.dates import add_months
from common.exceptions import BusinessError, LimitExceeded
from common.tasks import send_email
from crm.stages import seed_stages
from home_auth.models import User, UserManager
from home_auth.services import queue_invite, queue_password_reset
from hr.setup import set_up as set_up_hr
from ledger.services import today
from ledger.setup import set_up as set_up_books
from rbac.models import Membership
from rbac.services import seed_default_roles
from tenants import billing
from tenants.models import (
    Academy,
    AcademyBranding,
    AcademySubscription,
    BillingSettings,
    Discount,
    PlanPrice,
    PlatformInvoice,
    PlatformPlan,
)
from tenants.selectors import USAGE_LABELS, current_usage, plan_limits

logger = logging.getLogger(__name__)
Sub = AcademySubscription.Status
ACADEMY_FIELDS = [
    "name", "slug", "country", "timezone", "currency", "custom_domain",
    "legal_name", "gstin", "billing_address", "state",
]  # fmt: skip
ACADEMY_AUDIT_FIELDS = [*ACADEMY_FIELDS, "razorpay_key_id"]
ACADEMY_SAVE_FIELDS = [
    *ACADEMY_AUDIT_FIELDS,
    "razorpay_key_secret",
    "razorpay_webhook_secret",
    "updated_at",
]
PLAN_FIELDS = [
    "code", "name", "max_students", "max_trainers", "storage_gb",
    "live_hours_month", "transaction_fee_percent", "is_active",
]  # fmt: skip


# --- helpers ---------------------------------------------------------------
def lock_academy(academy: Academy) -> tuple[Academy, AcademySubscription]:
    """Lock the academy then its subscription (always in this order, to avoid deadlocks)."""
    academy = Academy.objects.select_for_update().get(pk=academy.pk)
    sub = (
        AcademySubscription.objects.select_for_update(of=("self",))
        .select_related("plan", "plan_price", "discount")
        .get(academy=academy)
    )
    return academy, sub


def _email_owner(academy: Academy, subject: str, body: str) -> None:
    to, name = academy.owner.email, academy.owner.get_short_name()
    transaction.on_commit(
        lambda: run_in_background(send_email, to, subject, subject, f"Hi {name},\n\n{body}")
    )


def _day(value: datetime) -> str:
    return date_format(timezone.localtime(value), "j M Y")


# --- onboarding --------------------------------------------------------------
@transaction.atomic
def onboard_academy(
    *,
    actor: User,
    academy: Academy,
    plan_price: PlanPrice,
    trial_days: int,
    admin_name: str,
    admin_email: str,
    admin_phone: str = "",
    discount: Discount | None = None,
) -> Academy:
    """W1: create the academy on trial, seed its roles and invite its first Academy Admin."""
    _check_available(plan_price)
    plan = plan_price.plan
    email = UserManager.clean_email(admin_email)
    user = User.objects.filter(email=email).first()
    if user is None:
        if admin_phone and User.objects.filter(phone=admin_phone).exists():
            raise BusinessError("That phone number belongs to another user.")
        user = User.objects.create_user(email, full_name=admin_name, phone=admin_phone or None)
    elif not user.is_active:
        raise BusinessError("That user account is locked. Unlock it first.")

    academy.owner = user
    academy.status = Academy.Status.TRIAL
    academy.save()
    AcademyBranding.objects.create(academy=academy, support_email=email)
    sub = AcademySubscription.objects.create(
        academy=academy,
        plan=plan,
        plan_price=plan_price,
        trial_ends_at=timezone.now() + timedelta(days=trial_days),
    )
    if discount:
        _give_discount(sub, discount)
    roles = seed_default_roles(academy, created_by=actor)
    seed_stages(academy)
    set_up_hr(academy)
    set_up_books(academy, today(academy))
    membership = Membership.objects.create(
        academy=academy, user=user, role=roles["academy_admin"], invited_by=actor
    )
    audit.record(
        "academy.created",
        academy,
        actor=actor,
        academy=academy,
        after={
            **audit.snapshot(academy, ACADEMY_FIELDS),
            "plan": str(plan_price),
            "discount": str(discount) if discount else None,
            "admin": email,
            "trial_ends_at": sub.trial_ends_at,
        },
    )
    from hr.people import employ  # it needs this module first

    with tenant_context(academy.pk):
        employ(membership)
    queue_invite(membership)
    return academy


@transaction.atomic
def update_academy(academy: Academy, *, actor: User) -> Academy:
    """Save edits made on a form-bound instance."""
    existing = Academy.objects.get(pk=academy.pk)
    before = {
        **audit.snapshot(existing, ACADEMY_AUDIT_FIELDS),
        "razorpay_configured": existing.is_razorpay_ready,
    }
    academy.save(update_fields=ACADEMY_SAVE_FIELDS)
    after = {
        **audit.snapshot(academy, ACADEMY_AUDIT_FIELDS),
        "razorpay_configured": academy.is_razorpay_ready,
    }
    audit.record(
        "academy.updated",
        academy,
        actor=actor,
        academy=academy,
        before=before,
        after=after,
    )
    return academy


@transaction.atomic
def resend_invite(academy: Academy, *, actor: User) -> None:
    membership = (
        Membership.objects.all_tenants()
        .filter(academy=academy, user=academy.owner, status=Membership.Status.INVITED)
        .first()
    )
    if membership is None:
        raise BusinessError("The academy admin has already accepted the invite.")
    audit.record("academy.invite_resent", academy, actor=actor, academy=academy)
    queue_invite(membership)


@transaction.atomic
def send_admin_password_reset(academy: Academy, *, actor: User) -> None:
    if not academy.owner.has_usable_password():
        raise BusinessError("The academy admin has not set a password yet. Resend the invite.")
    audit.record("academy.admin_password_reset_sent", academy, actor=actor, academy=academy)
    queue_password_reset(academy.owner)


# --- plan limits ---------------------------------------------------------------
def check_limit(academy: Academy, resource: str, adding: float = 1) -> None:
    """Call before creating students, trainers, uploads or live classes."""
    plan = PlatformPlan.objects.get(subscriptions__academy=academy)
    limit = plan_limits(plan)[resource]
    if current_usage(academy)[resource] + adding > limit:
        raise LimitExceeded(
            f"The {plan.name} plan allows {limit} {USAGE_LABELS[resource].lower()}. "
            "Upgrade the plan to add more."
        )


# --- plans ---------------------------------------------------------------------
def _check_available(plan_price: PlanPrice) -> None:
    if not (plan_price.is_active and plan_price.plan.is_active):
        raise BusinessError("This plan is not available.")


def _plan_snapshot(plan: PlatformPlan) -> dict:
    prices = {p.label: str(p.amount) if p.is_active else "off" for p in plan.prices.all()}
    return {**audit.snapshot(plan, PLAN_FIELDS), "prices": prices}


@transaction.atomic
def save_plan(plan: PlatformPlan, prices: list[PlanPrice], *, actor: User) -> PlatformPlan:
    """Save a plan with its new or edited prices."""
    before = _plan_snapshot(PlatformPlan.objects.get(pk=plan.pk)) if plan.pk else {}
    plan.save()
    for price in prices:
        price.plan = plan
        price.save()
    plan = PlatformPlan.objects.get(pk=plan.pk)
    audit.record(
        "plan.updated" if before else "plan.created",
        plan,
        actor=actor,
        before=before,
        after=_plan_snapshot(plan),
    )
    return plan


# --- discounts and billing settings ----------------------------------------------
@transaction.atomic
def save_discount(discount: Discount, *, actor: User) -> Discount:
    fields = ["name", "type", "value", "invoices", "valid_until", "is_active"]
    return audit.save_and_record(discount, "discount", fields, actor=actor)


@transaction.atomic
def save_billing_settings(config: BillingSettings, *, actor: User) -> BillingSettings:
    fields = [
        "legal_name", "address", "state", "gstin", "sac_code", "gst_rate", "prices_include_gst",
        "invoice_prefix", "payment_details",
    ]  # fmt: skip
    stored = BillingSettings.objects.filter(pk=1).first()
    before = audit.snapshot(stored, fields) if stored else {}
    config.pk = 1
    if stored is None:
        config.save(force_insert=True)
    else:
        config.save()
    config.refresh_from_db()
    audit.record(
        "billing_settings.updated",
        config,
        actor=actor,
        before=before,
        after=audit.snapshot(config, fields),
    )
    return config


def _give_discount(sub: AcademySubscription, discount: Discount) -> None:
    if not discount.can_be_given:
        raise BusinessError("This discount is no longer available.")
    sub.discount, sub.discount_left = discount, discount.invoices
    sub.save()


@transaction.atomic
def set_discount(academy: Academy, discount: Discount | None, *, actor: User, reason: str) -> None:
    """Give an academy a discount from its next invoice, or remove it with None."""
    academy, sub = lock_academy(academy)
    if academy.status == Academy.Status.CANCELLED:
        raise BusinessError("This academy is cancelled.")
    before = {"discount": str(sub.discount) if sub.discount else None}
    if discount:
        _give_discount(sub, discount)
    else:
        sub.discount = sub.discount_left = None
        sub.save()
    audit.record(
        "academy.discount_changed",
        academy,
        actor=actor,
        academy=academy,
        before=before,
        after={"discount": str(discount) if discount else None},
        reason=reason,
    )


# --- subscription actions --------------------------------------------------------
@transaction.atomic
def extend_trial(academy: Academy, days: int, *, actor: User, reason: str) -> None:
    academy, sub = lock_academy(academy)
    if sub.status not in (Sub.TRIAL, Sub.EXPIRED) or sub.current_period_end:
        raise BusinessError("Only an academy that has not paid yet can have its trial extended.")
    before = {"trial_ends_at": sub.trial_ends_at, "status": academy.status}
    sub.trial_ends_at = max(sub.trial_ends_at, timezone.now()) + timedelta(days=days)
    sub.status = Sub.TRIAL
    sub.save()
    if academy.suspended_by == Academy.SuspendedBy.BILLING:
        academy.status, academy.suspended_by = Academy.Status.TRIAL, ""
        academy.save()
    audit.record(
        "academy.trial_extended",
        academy,
        actor=actor,
        academy=academy,
        before=before,
        after={"trial_ends_at": sub.trial_ends_at, "status": academy.status},
        reason=reason,
    )
    _email_owner(
        academy,
        "Your B Academia trial was extended",
        f"The trial for {academy.name} now runs until {_day(sub.trial_ends_at)}.",
    )


@transaction.atomic
def change_plan(academy: Academy, plan_price: PlanPrice, *, actor: User, reason: str) -> None:
    academy, sub = lock_academy(academy)
    if academy.status == Academy.Status.CANCELLED:
        raise BusinessError("This academy is cancelled.")
    _check_available(plan_price)
    plan = plan_price.plan
    if academy.invoices.filter(status=PlatformInvoice.Status.PENDING).exists():
        raise BusinessError("Settle or void the open invoice before changing the plan.")
    usage, limits = current_usage(academy), plan_limits(plan)
    over = [
        f"{USAGE_LABELS[k].lower()} {usage[k]} of {limits[k]}"
        for k in limits
        if usage[k] > limits[k]
    ]
    if over:
        raise BusinessError(f"Usage is above the {plan.name} plan: {', '.join(over)}.")
    before = {"plan": str(sub.plan_price)}
    sub.plan, sub.plan_price = plan, plan_price
    sub.save()
    audit.record(
        "academy.plan_changed",
        academy,
        actor=actor,
        academy=academy,
        before=before,
        after={"plan": str(plan_price)},
        reason=reason,
    )


def _suspend(academy: Academy, by: str, *, actor: User | None, reason: str) -> None:
    before = {"status": academy.status}
    academy.status, academy.suspended_by = Academy.Status.SUSPENDED, by
    academy.save()
    audit.record(
        "academy.suspended",
        academy,
        actor=actor,
        academy=academy,
        before=before,
        after={"status": academy.status},
        reason=reason,
    )


@transaction.atomic
def suspend_academy(academy: Academy, *, actor: User, reason: str) -> None:
    academy, _ = lock_academy(academy)
    if academy.status not in (Academy.Status.TRIAL, Academy.Status.ACTIVE):
        raise BusinessError("Only a trial or active academy can be suspended.")
    _suspend(academy, Academy.SuspendedBy.ADMIN, actor=actor, reason=reason)
    _email_owner(
        academy,
        f"{academy.name} has been suspended",
        "Your academy on B Academia has been suspended. Reply to this email to talk to us.",
    )


@transaction.atomic
def reactivate_academy(academy: Academy, *, actor: User, reason: str) -> None:
    academy, sub = lock_academy(academy)
    if academy.status != Academy.Status.SUSPENDED:
        raise BusinessError("This academy is not suspended.")
    if sub.status == Sub.TRIAL:
        new_status = Academy.Status.TRIAL
    elif sub.status in (Sub.ACTIVE, Sub.PAST_DUE):
        new_status = Academy.Status.ACTIVE
    else:
        raise BusinessError(
            "The trial or paid period has ended. Extend the trial, or mark an invoice as paid."
        )
    academy.status, academy.suspended_by = new_status, ""
    academy.save()
    audit.record(
        "academy.reactivated",
        academy,
        actor=actor,
        academy=academy,
        before={"status": "suspended"},
        after={"status": new_status},
        reason=reason,
    )
    _email_owner(
        academy, f"{academy.name} is active again", "Your academy is back and ready to use."
    )


@transaction.atomic
def cancel_academy(academy: Academy, *, actor: User | None, reason: str) -> None:
    academy, sub = lock_academy(academy)
    if academy.status not in (Academy.Status.ACTIVE, Academy.Status.SUSPENDED):
        raise BusinessError("Suspend a trial academy before cancelling it.")
    before = {"status": academy.status}
    academy.status, academy.suspended_by = Academy.Status.CANCELLED, ""
    academy.cancelled_at = timezone.now()
    academy.save()
    sub.status = Sub.CANCELLED
    sub.save()
    academy.invoices.filter(status=PlatformInvoice.Status.PENDING).update(
        status=PlatformInvoice.Status.VOID, updated_at=timezone.now()
    )
    audit.record(
        "academy.cancelled",
        academy,
        actor=actor,
        academy=academy,
        before=before,
        after={"status": academy.status},
        reason=reason,
    )


# --- invoices ----------------------------------------------------------------------
def _create_invoice(
    academy: Academy, sub: AcademySubscription, *, actor: User | None
) -> PlatformInvoice:
    config = BillingSettings.load()
    if not config.is_ready:
        raise BusinessError("Fill in Billing settings first. GST invoices need those details.")
    now = timezone.now()
    bill = billing.quote(academy, sub, config)
    invoice = PlatformInvoice.objects.create(
        number=billing.next_invoice_number(config.invoice_prefix, timezone.localdate(now)),
        academy=academy,
        plan=sub.plan,
        months=sub.plan_price.months,
        list_price=bill.list_price,
        discount=sub.active_discount,
        discount_name=sub.active_discount.name if sub.active_discount else "",
        discount_amount=bill.discount,
        amount=bill.gst.taxable,
        tax=bill.gst.tax,
        cgst=bill.gst.cgst,
        sgst=bill.gst.sgst,
        igst=bill.gst.igst,
        gst_rate=config.gst_rate,
        prices_include_gst=config.prices_include_gst,
        seller=billing.seller_details(config),
        buyer=billing.buyer_details(academy, config),
        currency=settings.PLATFORM_CURRENCY,
        issued_at=now,
        due_at=now + timedelta(days=settings.BILLING_GRACE_DAYS),
    )
    if sub.active_discount and sub.discount_left is not None:
        sub.discount_left -= 1
        sub.save()
    audit.record(
        "invoice.issued",
        invoice,
        actor=actor,
        academy=academy,
        after={"total": invoice.total, "gst": invoice.tax, "plan": str(sub.plan_price)},
    )
    _email_owner(
        academy,
        f"Invoice {invoice.number} for {academy.name}",
        f"Your {sub.plan.name} plan invoice for {invoice.currency} {invoice.total} including GST "
        f"is due by {_day(invoice.due_at)}.",
    )
    return invoice


@transaction.atomic
def issue_invoice(academy: Academy, *, actor: User) -> PlatformInvoice:
    academy, sub = lock_academy(academy)
    if academy.status == Academy.Status.CANCELLED:
        raise BusinessError("This academy is cancelled.")
    if academy.invoices.filter(status=PlatformInvoice.Status.PENDING).exists():
        raise BusinessError("This academy already has an open invoice.")
    return _create_invoice(academy, sub, actor=actor)


@transaction.atomic
def mark_invoice_paid(
    invoice: PlatformInvoice, *, actor: User | None, account, paid_on: date, reference: str
) -> PlatformInvoice:
    """Record a payment and book it in accounting.

    Paid during the trial: the trial carries on and the plan starts when it ends.
    Otherwise the paid period starts, or is extended, straight away.
    """
    academy, sub = lock_academy(invoice.academy)
    invoice = PlatformInvoice.objects.select_for_update().get(pk=invoice.pk)
    if invoice.status != PlatformInvoice.Status.PENDING:
        raise BusinessError("Only a pending invoice can be marked as paid.")

    now = timezone.now()
    in_trial = sub.status == Sub.TRIAL and sub.trial_ends_at > now
    if sub.status in (Sub.TRIAL, Sub.ACTIVE, Sub.PAST_DUE) and sub.current_period_end:
        start = sub.current_period_end  # continue from the period already paid for
    elif in_trial:
        start = sub.trial_ends_at
    else:
        start = now
    end = add_months(start, invoice.months)

    invoice.status = PlatformInvoice.Status.PAID
    invoice.paid_at = now
    if paid_on != timezone.localdate(now):
        noon = datetime.combine(paid_on, time(12))
        invoice.paid_at = timezone.make_aware(noon)
    invoice.payment_reference = reference
    invoice.period_start, invoice.period_end = start, end
    invoice.save()

    if not (in_trial and sub.current_period_end):
        sub.current_period_start = start
    sub.current_period_end = end
    if not in_trial:
        sub.status = Sub.ACTIVE
    sub.save()
    before = {"academy_status": academy.status}
    if not in_trial and academy.suspended_by != Academy.SuspendedBy.ADMIN:
        academy.status, academy.suspended_by = Academy.Status.ACTIVE, ""
        academy.save()
    accounting.record_invoice_payment(invoice, account=account, date=paid_on, actor=actor)
    audit.record(
        "invoice.paid",
        invoice,
        actor=actor,
        academy=academy,
        before=before,
        after={"academy_status": academy.status, "reference": reference, "period_end": end},
    )
    starts = f"starts on {_day(start)}, after your trial, and " if in_trial else ""
    _email_owner(
        academy,
        f"Payment received for {academy.name}",
        f"Thank you. Invoice {invoice.number} is paid. Your plan {starts}runs until {_day(end)}.",
    )
    return invoice


@transaction.atomic
def void_invoice(invoice: PlatformInvoice, *, actor: User, reason: str) -> None:
    academy, sub = lock_academy(invoice.academy)
    invoice = PlatformInvoice.objects.select_for_update().get(pk=invoice.pk)
    if invoice.status != PlatformInvoice.Status.PENDING:
        raise BusinessError("Only a pending invoice can be voided.")
    invoice.status = PlatformInvoice.Status.VOID
    invoice.save()
    if invoice.discount_id and invoice.discount_id == sub.discount_id:
        if sub.discount_left is not None:
            sub.discount_left += 1  # a voided invoice does not use up the discount
            sub.save()
    audit.record(
        "invoice.voided",
        invoice,
        actor=actor,
        academy=academy,
        before={"status": "pending"},
        after={"status": "void"},
        reason=reason,
    )


# --- daily lifecycle job -----------------------------------------------------------
def run_lifecycle() -> dict[str, int]:
    """Trial reminders, trial expiry, renewals and non-payment suspension. Safe to re-run."""
    totals = {"reminded": 0, "trial_expired": 0, "activated": 0, "renewed": 0, "suspended": 0}
    ids = (
        AcademySubscription.objects.filter(status__in=[Sub.TRIAL, Sub.ACTIVE, Sub.PAST_DUE])
        .exclude(academy__status=Academy.Status.CANCELLED)
        .values_list("academy_id", flat=True)
    )
    failed = 0
    for academy_id in list(ids):
        try:
            result = _process_academy(academy_id)
        except Exception:
            # One broken academy must not stop the others; the job still fails loudly below.
            logger.exception("lifecycle failed for academy_id=%s", academy_id)
            failed += 1
            continue
        if result:
            totals[result] += 1
    logger.info("subscription lifecycle: %s failed=%s", totals, failed)
    if failed:
        raise RuntimeError(f"subscription lifecycle failed for {failed} academies")
    return totals


@transaction.atomic
def _process_academy(academy_id: int) -> str | None:
    academy, sub = lock_academy(Academy(pk=academy_id))
    now = timezone.now()
    grace = timedelta(days=settings.BILLING_GRACE_DAYS)

    if sub.status == Sub.TRIAL:
        if sub.trial_ends_at <= now and sub.is_paid_ahead:
            return _start_paid_plan(academy, sub)
        if sub.trial_ends_at <= now:
            sub.status = Sub.EXPIRED
            sub.save()
            if academy.status != Academy.Status.SUSPENDED:
                _suspend(
                    academy, Academy.SuspendedBy.BILLING, actor=None, reason="Trial period ended"
                )
            _email_owner(
                academy,
                "Your B Academia trial has ended",
                f"The trial for {academy.name} has ended. Choose a plan to keep going. "
                "Your data is safe.",
            )
            return "trial_expired"
        return None if sub.is_paid_ahead else _remind_trial(academy, sub)

    if sub.status == Sub.PAST_DUE and sub.current_period_end + grace <= now:
        sub.status = Sub.EXPIRED
        sub.save()
        if academy.status != Academy.Status.SUSPENDED:
            _suspend(academy, Academy.SuspendedBy.BILLING, actor=None, reason="Payment overdue")
        _email_owner(
            academy,
            f"{academy.name} has been suspended",
            "We did not receive payment for your plan. Pay the open invoice to reactivate.",
        )
        return "suspended"

    if sub.status == Sub.ACTIVE and sub.current_period_end <= now:
        if sub.cancel_at_period_end:
            cancel_academy(academy, actor=None, reason="Cancelled at the end of the period")
            return None
        sub.status = Sub.PAST_DUE
        sub.save()
        if not academy.invoices.filter(status=PlatformInvoice.Status.PENDING).exists():
            _create_invoice(academy, sub, actor=None)
        return "renewed"
    return None


def _start_paid_plan(academy: Academy, sub: AcademySubscription) -> str:
    sub.status = Sub.ACTIVE
    sub.save()
    if academy.status == Academy.Status.TRIAL:
        academy.status = Academy.Status.ACTIVE
        academy.save()
    audit.record(
        "academy.plan_started",
        academy,
        academy=academy,
        before={"subscription": "trial"},
        after={"subscription": "active"},
        reason="Trial ended, plan already paid",
    )
    _email_owner(
        academy,
        f"Your {sub.plan.name} plan has started",
        f"The trial for {academy.name} is over and your paid plan is now running. "
        f"It runs until {_day(sub.current_period_end)}.",
    )
    return "activated"


def _remind_trial(academy: Academy, sub: AcademySubscription) -> str | None:
    days_left = sub.trial_days_left
    due = [d for d in settings.TRIAL_REMINDER_DAYS if days_left <= d]
    if not due:
        return None
    key = f"trial:{sub.trial_ends_at:%Y%m%d}:{min(due)}"
    if sub.last_reminder_key == key:
        return None
    sub.last_reminder_key = key
    sub.save()
    _email_owner(
        academy,
        f"Your trial ends on {_day(sub.trial_ends_at)}",
        f"The B Academia trial for {academy.name} ends on {_day(sub.trial_ends_at)}. "
        "Choose a plan to keep your academy running.",
    )
    return "reminded"
