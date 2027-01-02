"""The monthly payroll: worked out, checked, approved, paid. And gratuity."""

from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from common import audit
from common.exceptions import BusinessError
from hr import leave, loans, pay
from hr.models import (
    Employee,
    ExpenseClaim,
    Gratuity,
    HrSettings,
    PayExtra,
    Payroll,
    Payslip,
    PayslipLine,
    Salary,
)
from hr.rules import not_own, settings_of, tell_employee, today
from ledger import payouts
from ledger import services as ledger
from ledger.models import AccountCode as A
from rbac.models import Membership

ZERO = Decimal(0)
# The PF limit changed during September 2026, so that month and earlier ones need other rules.
FIRST_MONTH = date(2026, 10, 1)
S, L = Payroll.Status, PayslipLine.Kind
SOURCE, PAYMENT = "payroll", "payroll_payment"
COPIED = [
    "name", "code", "job_title", "pan", "uan", "esi_number", "bank_name", "bank_account",
    "bank_ifsc",
]  # fmt: skip


def employed_in(month: date):
    """Everyone who worked here on at least one day of the month."""
    return Employee.objects.filter(joined_on__lte=pay.month_end(month)).filter(
        Q(left_on=None) | Q(left_on__gte=month)
    )


def salary_in(month: date, employees) -> dict[int, Salary]:
    """The salary of each person in that month: the latest one that has started."""
    rows = (
        Salary.objects.filter(employee__in=employees, starts_on__lte=month)
        .order_by("employee_id", "-starts_on")
        .distinct("employee_id")
        .prefetch_related("lines__component")
    )
    return {s.employee_id: s for s in rows}


def wages_of(salary: Salary | None, rules: HrSettings) -> Decimal:
    """The monthly wages that PF, ESI and gratuity count."""
    lines = [x for x in salary.lines.all() if x.component.kind == "earning"] if salary else []
    total = sum((x.amount for x in lines), ZERO)
    core = sum((x.amount for x in lines if x.component.is_wage), ZERO)
    return pay.paise(pay.wage_base(core, total, rules.wage_floor))


def _total(slip: Payslip, lines: list[PayslipLine]) -> None:
    sums: dict = defaultdict(lambda: ZERO)
    for line in lines:
        sums[line.kind] += line.amount
    slip.gross, slip.deductions = sums[L.EARNING], sums[L.DEDUCTION]
    slip.reimbursed = sums[L.REIMBURSEMENT]
    slip.net = slip.gross - slip.deductions + slip.reimbursed


def _build(payroll: Payroll) -> None:
    """Work everyone's pay out from what is known now. Lines added by hand are kept."""
    academy, month = payroll.academy, payroll.month
    rules, end = settings_of(academy), pay.month_end(month)
    employees = list(employed_in(month).select_related("membership__user", "department"))
    salaries = salary_in(month, employees)
    employees = [e for e in employees if e.pk in salaries]
    unpaid = leave.unpaid_days(rules, month, employees)
    by_hand = defaultdict(list)
    for line in PayslipLine.objects.filter(payslip__payroll=payroll, by_hand=True):
        by_hand[line.payslip_id].append(line)
    old = {s.employee_id: s for s in payroll.payslips.only("employee_id", "public_id")}
    claims = defaultdict(list)
    for c in (
        ExpenseClaim.objects.select_for_update(of=["self"])
        .filter(status=ExpenseClaim.Status.APPROVED, with_salary=True)
        .filter(Q(payslip=None) | Q(payslip__payroll=payroll))
        .select_related("category")
        .order_by("id")
    ):
        claims[c.employee_id].append(c)

    extras = defaultdict(list)
    for x in PayExtra.objects.filter(month=month, employee__in=employees).order_by("id"):
        extras[x.employee_id].append(x)
    owed = loans.due_in(month, employees)

    slips, lines = [], []
    for e in employees:
        first, last = max(month, e.joined_on), min(end, e.left_on or end)
        paid_days = Decimal((last - first).days + 1) - unpaid[e.pk]
        parts = [(x.component, x.amount) for x in salaries[e.pk].lines.all()]
        parts.sort(key=lambda p: (p[0].order, p[0].pk))
        found = pay.work_out(e, parts, month=month, paid_days=paid_days, rules=rules)
        slip = Payslip(
            academy=academy, payroll=payroll, employee=e,
            department=e.department.name if e.department else "",
            month_days=end.day, unpaid_days=unpaid[e.pk], paid_days=paid_days, wages=found.wages,
            pf_wages=found.pf.wages, pf_employee=found.pf.employee, pf_employer=found.pf.employer,
            eps_wages=found.pf.eps_wages, eps=found.pf.eps, edli=found.pf.edli,
            esi_employee=found.esi_employee, esi_employer=found.esi_employer,
            warnings=found.warnings, **{f: getattr(e, f) for f in COPIED},
        )  # fmt: skip
        if e.pk in old:
            slip.public_id = old[e.pk].public_id  # so its address stays the same
        own = [
            PayslipLine(academy=academy, payslip=slip, kind=k, name=n, amount=a, goes_to=g)
            for k, n, a, g in found.lines
        ]
        own += [
            PayslipLine(
                academy=academy, payslip=slip, kind=x.kind, name=x.name, amount=x.amount,
                goes_to=x.goes_to, by_hand=True,
            )
            for x in (by_hand[old[e.pk].pk] if e.pk in old else ())
        ]  # fmt: skip
        own += [
            PayslipLine(
                academy=academy, payslip=slip, kind=L.REIMBURSEMENT,
                name=f"{c.category.name}, {c.spent_on:%-d %b}"[:60], amount=c.approved_amount,
            )
            for c in claims[e.pk]
        ]  # fmt: skip
        own += [
            PayslipLine(academy=academy, payslip=slip, kind=x.kind, name=x.name, amount=x.amount)
            for x in extras[e.pk]
        ]
        _total(slip, own)
        for loan in owed.get(e.pk, ()):
            # Never more than the salary itself: an expense claim is their own money.
            part = min(loan.instalment, loan.left, max(slip.net - slip.reimbursed, ZERO))
            if part < min(loan.instalment, loan.left):
                slip.warnings.append("The pay is too low for the whole loan instalment.")
            if part:
                own.append(
                    PayslipLine(
                        academy=academy, payslip=slip, kind=L.DEDUCTION, name="Loan instalment",
                        amount=part, goes_to="adv", loan=loan,
                    )
                )  # fmt: skip
            _total(slip, own)
        if slip.net < 0:
            slip.warnings.append("The deductions are more than the pay.")
        slips.append(slip)
        lines += own
    payroll.payslips.all().delete()
    Payslip.objects.bulk_create(slips)
    PayslipLine.objects.bulk_create(lines)
    taken = []
    for slip in slips:
        for c in claims[slip.employee_id]:
            c.payslip = slip
            taken.append(c)
    ExpenseClaim.objects.bulk_update(taken, ["payslip"])
    base = sum((s.pf_wages for s in slips), ZERO)
    charge = pay.rupees(base * rules.pf_admin_rate / 100)
    payroll.pf_admin = max(charge, rules.pf_admin_minimum) if base else ZERO
    payroll.save()


def _held(payroll: Payroll, *statuses: str) -> Payroll:
    found = Payroll.objects.select_for_update(of=["self"]).select_related("academy")
    payroll = found.get(pk=payroll.pk)
    if payroll.status not in statuses:
        raise BusinessError(f"This payroll is {payroll.get_status_display().lower()} already.")
    return payroll


@transaction.atomic
def start(academy, *, actor: Membership, month: date) -> Payroll:
    month = month.replace(day=1)
    if month < FIRST_MONTH:
        raise BusinessError(f"Payroll can be made from {FIRST_MONTH:%B %Y} on.")
    if month > today(academy):
        raise BusinessError("That month has not begun.")
    HrSettings.objects.select_for_update().get(academy=academy)
    if Payroll.objects.filter(month=month).exists():
        raise BusinessError(f"There is a payroll for {month:%B %Y} already.")
    payroll = Payroll.objects.create(academy=academy, month=month)
    _build(payroll)
    if not payroll.payslips.exists():
        raise BusinessError("Nobody has a salary in that month. Set salaries first.")
    audit.record("payroll.started", payroll, actor=actor.user, academy=academy)
    return payroll


@transaction.atomic
def recalculate(payroll: Payroll) -> Payroll:
    payroll = _held(payroll, S.DRAFT)
    _build(payroll)
    return payroll


@transaction.atomic
def discard(payroll: Payroll, *, actor: Membership) -> None:
    payroll = _held(payroll, S.DRAFT)
    audit.record("payroll.discarded", payroll, actor=actor.user, academy=payroll.academy)
    payroll.delete()


@transaction.atomic
def add_line(
    slip: Payslip, *, actor: Membership, kind: str, name: str, amount: Decimal, goes_to: str = ""
) -> None:
    """Something for this month only, such as a bonus. It does not count for PF or ESI."""
    payroll = _held(slip.payroll, S.DRAFT)
    not_own(slip.employee, actor, "payroll.run")
    line = PayslipLine.objects.create(
        academy=payroll.academy, payslip=slip, kind=kind, name=name, amount=amount,
        goes_to=goes_to if kind == L.DEDUCTION else "", by_hand=True,
    )  # fmt: skip
    _retotal(slip)
    _log_line("added", line, slip, actor)


@transaction.atomic
def remove_line(slip: Payslip, line: PayslipLine, *, actor: Membership) -> None:
    _held(slip.payroll, S.DRAFT)
    not_own(slip.employee, actor, "payroll.run")
    if not line.by_hand:
        raise BusinessError("This comes from their salary. Change it there.")
    _log_line("removed", line, slip, actor)
    line.delete()
    _retotal(slip)


def _retotal(slip: Payslip) -> None:
    _total(slip, list(slip.lines.all()))
    text = "The deductions are more than the pay."
    slip.warnings = [w for w in slip.warnings if w != text] + ([text] if slip.net < 0 else [])
    slip.save()


def _log_line(what: str, line: PayslipLine, slip: Payslip, actor: Membership) -> None:
    audit.record(
        f"payroll.line_{what}", slip.payroll, actor=actor.user, academy=slip.academy,
        after={"employee": slip.name, "line": line.name},
    )  # fmt: skip


# --- approving and paying -----------------------------------------------------------------
def totals(payroll: Payroll) -> dict:
    names = [
        "gross", "deductions", "reimbursed", "net", "pf_wages", "pf_employee", "pf_employer",
        "eps", "edli", "esi_employee", "esi_employer",
    ]  # fmt: skip
    found = payroll.payslips.order_by().aggregate(**{n: Sum(n) for n in names})
    found = {n: found[n] or ZERO for n in names}
    taken = dict(
        PayslipLine.objects.filter(payslip__payroll=payroll, kind=L.DEDUCTION)
        .order_by()
        .values_list("goes_to")
        .annotate(Sum("amount"))
    )
    found |= {"tds": taken.get("tds", ZERO), "pt": taken.get("pt", ZERO)}
    found["loans"] = taken.get("adv", ZERO)
    found["other_deductions"] = taken.get("", ZERO)
    found["pf_admin"] = payroll.pf_admin
    own = ("pf_employer", "eps", "edli", "pf_admin")
    found["pf_cost"] = sum(found[n] for n in own)
    found["pf_total"] = found["pf_cost"] + found["pf_employee"]
    found["esi_total"] = found["esi_employee"] + found["esi_employer"]
    found["cost"] = found["gross"] + found["pf_cost"] + found["esi_employer"]
    return found


def _figures(payroll: Payroll) -> list:
    return list(
        payroll.payslips.order_by("employee").values_list("employee", "gross", "net", "wages")
    )


def approve(payroll: Payroll, *, actor: Membership) -> Payroll:
    """Fix the figures and show everyone their payslip. They are worked out once more first: if
    something changed since they were checked, they are shown again instead."""
    with transaction.atomic():
        payroll = _held(payroll, S.DRAFT)
        before = _figures(payroll)
        _build(payroll)
        is_same = before == _figures(payroll)
        if is_same:
            _approve(payroll, actor)
    if not is_same:
        raise BusinessError(
            "Leave, salaries or claims changed since this was worked out. The figures are up to "
            "date now: check them and approve again."
        )
    return payroll


def _approve(payroll: Payroll, actor: Membership) -> None:
    if payroll.payslips.filter(net__lt=0).exists():
        raise BusinessError("For some people the deductions are more than the pay. Correct that.")
    if not payroll.payslips.exists():
        raise BusinessError("There is nobody in this payroll.")
    payroll.status = S.APPROVED
    payroll.approved_by, payroll.approved_at = actor.user, timezone.now()
    payroll.save()
    loans.collect(payroll, actor=actor)
    t = totals(payroll)
    ledger.post(
        payroll.academy, day=pay.month_end(payroll.month), source=SOURCE,
        source_id=payroll.public_id, note=str(payroll), actor=actor.user,
        lines=[
            (A.SALARIES, t["gross"]),
            (A.EMPLOYER_PF, t["pf_cost"]),
            (A.EMPLOYER_ESI, t["esi_employer"]),
            (A.PF_PAYABLE, -t["pf_employee"]),
            (A.EMPLOYER_PF_PAYABLE, -t["pf_cost"]),
            (A.ESI_PAYABLE, -t["esi_employee"]),
            (A.EMPLOYER_ESI_PAYABLE, -t["esi_employer"]),
            (A.TDS_PAYABLE, -t["tds"]),
            (A.PT_PAYABLE, -t["pt"]),
            (A.STAFF_LOANS, -t["loans"]),
            (A.STAFF_RECOVERIES, -t["other_deductions"]),
            (A.SALARIES_PAYABLE, -(t["net"] - t["reimbursed"])),
        ],
    )  # fmt: skip
    audit.record(
        "payroll.approved", payroll, actor=actor.user, academy=payroll.academy,
        after={"people": payroll.payslips.count()},
    )  # fmt: skip
    people = payroll.payslips.count()
    payouts.ask(
        "salary", payroll.public_id, actor=actor, amount=t["net"],
        payee="1 employee" if people == 1 else f"{people} employees",
        about=f"Salaries for {payroll.month:%B %Y}.",
    )  # fmt: skip
    for slip in payroll.payslips.select_related("employee__membership"):
        tell_employee(
            slip.employee,
            title=f"Payslip for {payroll.month:%B %Y}",
            body=f"Your payslip for {payroll.month:%B %Y} is ready.",
            link=f"/my-hr/payslips/{slip.public_id}",
            button="View payslip",
        )


@transaction.atomic
def reopen(payroll: Payroll, *, actor: Membership, reason: str) -> Payroll:
    """Before Accounts approves the payment, an approved payroll can go back to a draft."""
    payroll = _held(payroll, S.APPROVED)
    payouts.take_back("salary", payroll.public_id, actor=actor)
    payroll.status, payroll.approved_by, payroll.approved_at = S.DRAFT, None, None
    payroll.save()
    loans.give_back(payroll)
    ledger.reverse(SOURCE, payroll.public_id, day=today(payroll.academy), actor=actor.user)
    audit.record(
        "payroll.reopened", payroll, actor=actor.user, academy=payroll.academy, reason=reason
    )
    return payroll


@transaction.atomic
def mark_paid(
    payroll: Payroll, *, actor: Membership, paid_on: date, method: str, ledger_from,
    reference: str = "",
) -> Payroll:  # fmt: skip
    """Record that the salaries went out. Only `ledger.payouts.pay` calls this."""
    payroll = _held(payroll, S.APPROVED)
    if paid_on > today(payroll.academy):
        raise BusinessError("The payment date has not come yet.")
    payouts.settle(
        "salary", payroll.public_id, actor=actor, paid_on=paid_on, ledger=ledger_from,
        reference=reference,
    )  # fmt: skip
    payroll.status, payroll.paid_on = S.PAID, paid_on
    payroll.method, payroll.reference = method, reference
    payroll.save()
    ExpenseClaim.objects.filter(payslip__payroll=payroll).update(
        status=ExpenseClaim.Status.PAID, paid_on=paid_on, method=method, reference=reference,
        updated_at=timezone.now(),
    )  # fmt: skip
    t = totals(payroll)
    ledger.post(
        payroll.academy, day=paid_on, source=PAYMENT, source_id=payroll.public_id,
        note=f"{payroll}: paid", actor=actor.user,
        lines=[
            (A.SALARIES_PAYABLE, t["net"] - t["reimbursed"]),
            (A.CLAIMS_PAYABLE, t["reimbursed"]),
            (ledger_from, -t["net"]),
        ],
        reference=reference,
    )  # fmt: skip
    audit.record(
        "payroll.paid", payroll, actor=actor.user, academy=payroll.academy,
        after={"paid_on": paid_on, "method": method, "reference": reference},
    )  # fmt: skip
    return payroll


# --- gratuity ----------------------------------------------------------------------------
def gratuity_due(employees: list[Employee], academy) -> list[tuple[Employee, pay.GratuityDue]]:
    """What each would get if they left today, or got on their last day."""
    rules, now = settings_of(academy), today(academy)
    salaries = salary_in(now.replace(day=1), employees)
    return [
        (e, pay.gratuity(e, wages_of(salaries.get(e.pk), rules), on=now, rules=rules))
        for e in employees
    ]


def _gratuity_of(employee: Employee, amount: Decimal, note: str) -> pay.GratuityDue:
    """Checks that it can be paid, and says what was worked out."""
    academy = employee.academy
    if not employee.left_on or employee.left_on > today(academy):
        raise BusinessError("Gratuity is paid after someone leaves. Record their last day first.")
    if Gratuity.objects.filter(employee=employee).exists():
        raise BusinessError("Their gratuity is paid already.")
    [(_, due)] = gratuity_due([employee], academy)
    if (amount != due.amount or not due.is_due) and not note:
        raise BusinessError("This is not what was worked out. Say why in the note.")
    return due


@transaction.atomic
def ask_gratuity(employee: Employee, *, actor: Membership, amount: Decimal, note: str = ""):
    """Send it to Accounts on its own, without a final settlement."""
    employee = Employee.objects.select_for_update().get(pk=employee.pk)
    not_own(employee, actor, "payroll.pay")
    _gratuity_of(employee, amount, note)
    payouts.check_free("settlement", employee.public_id)
    return payouts.ask(
        "gratuity", employee.public_id, actor=actor, payee=employee.name, about="Gratuity.",
        amount=amount, data={"note": note},
    )  # fmt: skip


@transaction.atomic
def pay_gratuity(
    employee: Employee, *, actor: Membership, amount: Decimal, paid_on: date, method: str,
    ledger_from=None, reference: str = "", note: str = "", is_settled: bool = False,
) -> Gratuity:  # fmt: skip
    """`is_settled` when the final settlement pays it, which writes the books itself."""
    employee = Employee.objects.select_for_update().get(pk=employee.pk)
    academy = employee.academy
    if is_settled:
        payouts.check_free("gratuity", employee.public_id)
    else:
        not_own(employee, actor, "payout.pay")
    due = _gratuity_of(employee, amount, note)
    if not employee.left_on <= paid_on <= today(academy):
        raise BusinessError("The payment date must be between their last day and today.")
    found = Gratuity.objects.create(
        academy=academy, employee=employee, wages=due.wages, years=due.years,
        worked_out=due.amount if due.is_due else ZERO, amount=amount, note=note, paid_on=paid_on,
        method=method, reference=reference, by_user=actor.user,
    )  # fmt: skip
    if not is_settled:
        payouts.settle(
            "gratuity", employee.public_id, actor=actor, paid_on=paid_on, ledger=ledger_from,
            reference=reference,
        )  # fmt: skip
        ledger.post(
            academy, day=paid_on, source="gratuity", source_id=found.public_id,
            note=f"Gratuity of {employee.name}"[:200], actor=actor.user,
            lines=[(A.GRATUITY, amount), (ledger_from, -amount)],
            reference=reference,
        )  # fmt: skip
    audit.record(
        "employee.gratuity_paid", employee, actor=actor.user, academy=academy, reason=note,
        after={"paid_on": paid_on},
    )  # fmt: skip
    return found
