"""Loans and advances without interest, extra pay for one month, and arrears."""

from datetime import date
from decimal import ROUND_UP, Decimal

from django.db import transaction
from django.db.models import F

from common import audit
from common.exceptions import BusinessError
from hr.models import Employee, Loan, PayExtra, Payroll, PayslipLine, Repayment
from hr.rules import CLOSED, closed_slips, hold, not_own, tell_employee, today
from ledger import payouts
from ledger import services as ledger
from ledger.models import AccountCode as A
from rbac.models import Membership

MANAGE, GIVEN, BACK = "loan.manage", "loan", "loan_repayment"
ZERO = Decimal(0)


def _log(loan: Loan, what: str, actor: Membership, note: str = "") -> None:
    audit.record(
        f"loan.{what}", loan, actor=actor.user, academy=loan.academy, reason=note,
        after={"employee": str(loan.employee)},
    )  # fmt: skip


def grant(
    employee: Employee, *, actor: Membership, amount: Decimal, months: int, starts_on: date,
    note: str = "", request=None,
) -> Loan:  # fmt: skip
    if request is None:
        not_own(employee, actor, MANAGE)
    if employee.left_on:
        raise BusinessError("Someone who leaves cannot take a loan.")
    loan = Loan.objects.create(
        academy=employee.academy, employee=employee, amount=amount, note=note, request=request,
        # Rounded up to whole rupees, so the last one is the smaller.
        instalment=min((amount / months).quantize(Decimal(1), ROUND_UP), amount),
        starts_on=starts_on.replace(day=1),
    )  # fmt: skip
    _log(loan, "granted", actor)
    payouts.ask(
        "loan", loan.public_id, actor=actor, employee=employee, payee=employee.name,
        about=f"Advance or loan, ₹{loan.instalment:,.2f} back each month from "
        f"{loan.starts_on:%B %Y}.", amount=amount,
    )  # fmt: skip
    return loan


def _held(loan: Loan) -> Loan:
    hold(loan.employee)
    return (
        Loan.objects.select_for_update(of=["self"])
        .select_related("employee__membership__user", "academy")
        .get(pk=loan.pk)
    )


@transaction.atomic
def pay_out(
    loan: Loan, *, actor: Membership, paid_on: date, method: str, ledger_from, reference: str = ""
) -> Loan:
    """Only `ledger.payouts.pay` calls this."""
    loan = _held(loan)
    not_own(loan.employee, actor, "payout.pay")
    if loan.paid_on:
        raise BusinessError("This loan was given already.")
    if paid_on > today(loan.academy):
        raise BusinessError("The payment date has not come yet.")
    payouts.settle(
        "loan", loan.public_id, actor=actor, paid_on=paid_on, ledger=ledger_from,
        reference=reference,
    )  # fmt: skip
    loan.paid_on, loan.method, loan.reference = paid_on, method, reference
    loan.save()
    ledger.post(
        loan.academy, day=paid_on, source=GIVEN, source_id=loan.public_id,
        note=f"Loan to {loan.employee.name}"[:200], actor=actor.user,
        lines=[(A.STAFF_LOANS, loan.amount), (ledger_from, -loan.amount)],
        reference=reference,
    )  # fmt: skip
    _log(loan, "given", actor)
    tell_employee(
        loan.employee, title="Your advance or loan was paid",
        body=f"₹{loan.amount:,.2f} was sent to you. ₹{loan.instalment:,.2f} is taken from your "
        f"salary each month from {loan.starts_on:%B %Y}.", link="/my-hr/loans",
    )  # fmt: skip
    return loan


@transaction.atomic
def drop(loan: Loan, *, actor: Membership) -> None:
    """One that was agreed but never given."""
    loan = _held(loan)
    if loan.paid_on:
        raise BusinessError("This loan was given already.")
    payouts.take_back("loan", loan.public_id, actor=actor)
    _log(loan, "dropped", actor)
    loan.delete()


@transaction.atomic
def change(loan: Loan, *, actor: Membership, instalment: Decimal, starts_on: date) -> Loan:
    """Other instalments, or a pause until a later month."""
    loan = _held(loan)
    not_own(loan.employee, actor, MANAGE)
    if instalment > loan.amount:
        raise BusinessError("An instalment cannot be more than the loan.")
    before = audit.snapshot(loan, ["instalment", "starts_on"])
    loan.instalment, loan.starts_on = instalment, starts_on.replace(day=1)
    loan.save()
    audit.record_update("loan.changed", loan, before, actor=actor.user, academy=loan.academy)
    return loan


def _take(loan: Loan, amount: Decimal, **how) -> Repayment:
    Loan.objects.filter(pk=loan.pk).update(repaid=F("repaid") + amount)
    return Repayment.objects.create(academy_id=loan.academy_id, loan=loan, amount=amount, **how)


@transaction.atomic
def pay_back(
    loan: Loan, *, actor: Membership, amount: Decimal, paid_on: date, method: str,
    reference: str = "",
) -> Loan:  # fmt: skip
    """Money the person gave back themselves."""
    from hr.expenses import paid_from

    loan = _held(loan)
    not_own(loan.employee, actor, MANAGE)
    if not loan.paid_on:
        raise BusinessError("This loan was not given yet.")
    if amount > loan.left:
        raise BusinessError(f"Only ₹{loan.left:,.2f} is left to pay back.")
    if not loan.paid_on <= paid_on <= today(loan.academy):
        raise BusinessError("The date must be between when it was given and today.")
    row = _take(loan, amount, day=paid_on, method=method, reference=reference, by_user=actor.user)
    ledger.post(
        loan.academy, day=paid_on, source=BACK, source_id=row.public_id,
        note=f"Loan paid back by {loan.employee.name}"[:200], actor=actor.user,
        lines=[(paid_from(method), amount), (A.STAFF_LOANS, -amount)],
    )  # fmt: skip
    _log(loan, "paid_back", actor)
    loan.refresh_from_db()
    return loan


# --- with the salary ---------------------------
def due_in(month: date, employees) -> dict[int, list[Loan]]:
    """The loans that an instalment is taken for in that month."""
    found: dict = {}
    for loan in Loan.objects.filter(
        employee__in=employees, starts_on__lte=month, paid_on__isnull=False, repaid__lt=F("amount")
    ).order_by("id"):
        found.setdefault(loan.employee_id, []).append(loan)
    return found


def collect(payroll: Payroll, *, actor: Membership) -> None:
    """Write down the instalments of a payroll that is approved."""
    lines = PayslipLine.objects.filter(payslip__payroll=payroll, loan__isnull=False)
    for line in lines.select_related("loan"):
        loan = Loan.objects.select_for_update().get(pk=line.loan_id)
        if line.amount > loan.left:
            raise BusinessError("A loan was paid back meanwhile. Work the payroll out again.")
        _take(loan, line.amount, day=payroll.month, payroll=payroll, by_user=actor.user)


def give_back(payroll: Payroll) -> None:
    """The payroll is open again, so its instalments are not taken yet."""
    for row in Repayment.objects.filter(payroll=payroll):
        Loan.objects.filter(pk=row.loan_id).update(repaid=F("repaid") - row.amount)
        row.delete()


# --- extra pay ---------------------------
def add_extra(
    employee: Employee, *, actor: Membership, month: date, kind: str, name: str, amount: Decimal
) -> PayExtra:
    month = month.replace(day=1)
    if Payroll.objects.filter(month=month, status__in=CLOSED).exists():
        raise BusinessError(f"The payroll for {month:%B %Y} is approved. Choose a later month.")
    if employee.left_on and month > employee.left_on:
        raise BusinessError(f"{employee.name} will have left by then.")
    found = PayExtra.objects.create(
        academy=employee.academy, employee=employee, month=month, kind=kind, name=name[:60],
        amount=amount, by_user=actor.user,
    )  # fmt: skip
    audit.record(
        "extra_pay.added", employee, actor=actor.user, academy=employee.academy,
        after={"month": month, "name": name},
    )  # fmt: skip
    return found


@transaction.atomic
def give_extra(employees: list[Employee], *, actor: Membership, **data) -> int:
    """The same bonus for several people."""
    for employee in employees:
        not_own(employee, actor, "payroll.run")
        add_extra(employee, actor=actor, **data)
    return len(employees)


@transaction.atomic
def remove_extra(extra: PayExtra, *, actor: Membership) -> None:
    if Payroll.objects.filter(month=extra.month, status__in=CLOSED).exists():
        raise BusinessError(f"The payroll for {extra.month:%B %Y} is approved.")
    audit.record(
        "extra_pay.removed", extra.employee, actor=actor.user, academy=extra.academy,
        before={"month": extra.month, "name": extra.name},
    )  # fmt: skip
    extra.delete()


def arrears(employee: Employee, *, new_gross: Decimal, since: date, until: date) -> Decimal:
    """What a raise that counts from an earlier month adds for the months already paid."""
    from hr.pay import paise
    from hr.payroll import salary_in

    total = ZERO
    slips = closed_slips(employee).filter(payroll__month__gte=since, payroll__month__lt=until)
    for slip in slips.select_related("payroll"):
        old = salary_in(slip.payroll.month, [employee]).get(employee.pk)
        before = sum(
            (x.amount for x in old.lines.all() if x.component.kind == "earning"), ZERO
        ) if old else ZERO  # fmt: skip
        total += (new_gross - before) * slip.paid_days / slip.month_days
    return paise(total)
