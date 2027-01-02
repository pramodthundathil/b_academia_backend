"""Full and final settlement: everything besides the last salary, which the payroll pays."""

from datetime import date
from decimal import Decimal

from django.db import transaction
from django.db.models import F

from common import audit
from common.exceptions import BusinessError
from hr import leave, loans, payroll
from hr.expenses import paid_from
from hr.models import (
    Employee,
    ExpenseClaim,
    LeaveType,
    Loan,
    Payslip,
    Settlement,
    SettlementLine,
)
from hr.pay import paise
from hr.rules import CLOSED, hold, not_own, settings_of, tell_employee, today
from ledger import payouts
from ledger import services as ledger
from ledger.models import AccountCode as A
from rbac.models import Membership
from talent.models import Asset

PAY = "payroll.pay"
Src = SettlementLine.Source
ZERO = Decimal(0)


def _gross(employee: Employee) -> Decimal:
    month = employee.left_on.replace(day=1)
    salary = payroll.salary_in(month, [employee]).get(employee.pk)
    lines = salary.lines.all() if salary else []
    return sum((x.amount for x in lines if x.component.kind == "earning"), ZERO)


def _work_out(settlement: Settlement) -> None:
    """Gratuity, leave left and loans. Lines added by hand stay."""
    e, academy = settlement.employee, settlement.academy
    found = []
    if not hasattr(e, "gratuity"):
        [(_, due)] = payroll.gratuity_due([e], academy)
        if due.is_due and due.amount:
            found.append(("earning", Src.GRATUITY, "Gratuity", due.amount, None))
    rules = settings_of(academy)
    day_pay = _gross(e) / 30
    types = list(LeaveType.objects.filter(is_paid=True, pays_out=True))
    for b in leave.balances(e, leave.leave_year(rules, e.left_on), rules, types):
        if b["left"] > 0 and day_pay:
            days = f"{b['left'].normalize():f}"
            name = f"{b['type'].name}: {days} days left"[:80]
            found.append(("earning", Src.LEAVE, name, paise(b["left"] * day_pay), None))
    for loan in Loan.objects.filter(employee=e, paid_on__isnull=False, repaid__lt=F("amount")):
        found.append(("deduction", Src.LOAN, "Loan not paid back yet", loan.left, loan))
    settlement.lines.exclude(source=Src.HAND).delete()
    SettlementLine.objects.bulk_create(
        SettlementLine(
            academy=academy, settlement=settlement, kind=k, source=s, name=n, amount=a, loan=loan
        )
        for k, s, n, a, loan in found
    )


def _open(employee: Employee, actor: Membership, code=PAY, changes=True) -> Settlement:
    employee = hold(employee)
    not_own(employee, actor, code)
    found = (
        Settlement.objects.filter(employee=employee)
        .select_related("employee__membership__user", "academy")
        .first()
    )
    if found is None:
        raise BusinessError("Start the settlement first.")
    if found.paid_on:
        raise BusinessError("This settlement is paid already.")
    if changes:
        payouts.check_free("settlement", employee.public_id)
    return found


@transaction.atomic
def start(employee: Employee, *, actor: Membership) -> Settlement:
    """Also works an open one out again."""
    employee = hold(employee)
    not_own(employee, actor, PAY)
    if not employee.left_on:
        raise BusinessError("Record their last day first.")
    settlement, is_new = Settlement.objects.get_or_create(
        employee=employee, defaults={"academy": employee.academy, "by_user": actor.user}
    )
    if settlement.paid_on:
        raise BusinessError("This settlement is paid already.")
    for kind in ("settlement", "gratuity"):
        payouts.check_free(kind, employee.public_id)
    _work_out(settlement)
    if is_new:
        audit.record("settlement.started", employee, actor=actor.user, academy=employee.academy)
    return settlement


@transaction.atomic
def add_line(employee: Employee, *, actor: Membership, kind: str, name: str, amount: Decimal):
    settlement = _open(employee, actor)
    SettlementLine.objects.create(
        academy=settlement.academy, settlement=settlement, kind=kind, name=name, amount=amount
    )
    return settlement


@transaction.atomic
def remove_line(employee: Employee, line_id, *, actor: Membership) -> Settlement:
    settlement = _open(employee, actor)
    settlement.lines.filter(public_id=line_id).delete()
    return settlement


def net(settlement: Settlement) -> Decimal:
    return sum(
        (x.amount if x.kind == "earning" else -x.amount for x in settlement.lines.all()), ZERO
    )


def to_check(employee: Employee) -> list[str]:
    """What is still open before someone is settled."""
    found = []
    month = employee.left_on.replace(day=1)
    is_paid = Payslip.objects.filter(
        employee=employee, payroll__month=month, payroll__status__in=CLOSED
    ).exists()
    if not is_paid and _gross(employee):
        found.append(f"The payroll for {month:%B %Y}, with their last salary, is not approved yet.")
    if n := ExpenseClaim.objects.filter(
        employee=employee, status__in=["requested", "approved"]
    ).count():
        found.append(f"{n} expense claim{'s are' if n > 1 else ' is'} not paid yet.")
    if names := list(Asset.objects.filter(holder=employee).values_list("name", flat=True)[:10]):
        found.append(f"Not given back: {', '.join(names)}.")
    if n := employee.tasks.filter(when="leaving", done_at=None).count():
        found.append(f"{n} thing{'s' if n > 1 else ''} to do for leaving.")
    return found


@transaction.atomic
def send(employee: Employee, *, actor: Membership) -> Settlement:
    """Ask Accounts to pay it. The lines stay as they are from now on."""
    settlement = _open(employee, actor)
    amount = net(settlement)
    if amount <= 0:
        raise BusinessError("There is nothing to pay them. Record it here instead.")
    payouts.check_free("gratuity", employee.public_id)
    payouts.ask(
        "settlement", employee.public_id, actor=actor, payee=settlement.employee.name,
        about="Final settlement.", amount=amount,
    )  # fmt: skip
    return settlement


@transaction.atomic
def take_back(employee: Employee, *, actor: Membership) -> None:
    hold(employee)
    payouts.take_back("settlement", employee.public_id, actor=actor)


@transaction.atomic
def pay(
    employee: Employee, *, actor: Membership, paid_on: date, method: str, ledger_from=None,
    reference: str = "", note: str = "",
) -> Settlement:  # fmt: skip
    """Record that it was paid. Accounts does that when there is something to pay; HR does when the
    person owed money, or nothing is left either way."""
    if ledger_from:
        settlement = _open(employee, actor, "payout.pay", changes=False)
    else:
        settlement = _open(employee, actor)
        if net(settlement) > 0:
            raise BusinessError("Send this to Accounts, who pay it.")
    e, academy = settlement.employee, settlement.academy
    if not e.left_on <= paid_on <= today(academy):
        raise BusinessError("The payment date must be between their last day and today.")
    lines = list(settlement.lines.select_related("loan"))
    if not lines:
        raise BusinessError("There is nothing in this settlement.")
    if ledger_from:
        found = payouts.settle(
            "settlement", employee.public_id, actor=actor, paid_on=paid_on, ledger=ledger_from,
            reference=reference,
        )  # fmt: skip
        if found.amount != net(settlement):
            raise BusinessError("The settlement changed meanwhile. HR has to send it again.")
    sums = {A.GRATUITY: ZERO, A.SALARIES: ZERO, A.STAFF_RECOVERIES: ZERO, A.STAFF_LOANS: ZERO}
    for line in lines:
        if line.source == Src.GRATUITY:
            sums[A.GRATUITY] += line.amount
            payroll.pay_gratuity(
                e, actor=actor, amount=line.amount, paid_on=paid_on, method=method,
                reference=reference, note="Final settlement", is_settled=True,
            )  # fmt: skip
        elif line.source == Src.LOAN:
            loan = Loan.objects.select_for_update().get(pk=line.loan_id)
            if line.amount != loan.left:
                raise BusinessError("The loan changed meanwhile. Work it out again.")
            sums[A.STAFF_LOANS] -= line.amount
            loans._take(loan, line.amount, day=paid_on, settlement=settlement, by_user=actor.user)
        elif line.kind == "earning":
            sums[A.SALARIES] += line.amount
        else:
            sums[A.STAFF_RECOVERIES] -= line.amount
    settlement.paid_on, settlement.method = paid_on, method
    settlement.reference, settlement.note = reference, note
    settlement.save()
    ledger.post(
        academy, day=paid_on, source="settlement", source_id=settlement.public_id,
        note=f"Final settlement of {e.name}"[:200], actor=actor.user,
        lines=[*sums.items(), (ledger_from or paid_from(method), -sum(sums.values()))],
        reference=reference,
    )  # fmt: skip
    audit.record(
        "settlement.paid", e, actor=actor.user, academy=academy, after={"paid_on": paid_on}
    )
    tell_employee(
        e, title="Your final settlement", body="Your final settlement is complete.", link="/my-hr"
    )
    return settlement
