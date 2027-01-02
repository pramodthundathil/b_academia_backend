"""Expense claims, from asking to being paid."""

from datetime import date
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from common import audit
from common.exceptions import BusinessError
from courses import files
from hr import approvals
from hr.models import Employee, ExpenseCategory, ExpenseClaim, ExpenseReceipt, PayMethod
from hr.rules import CLOSED, hold, not_own, tell_employee, today
from ledger import payouts
from ledger import services as ledger
from ledger.models import AccountCode as A
from rbac.models import Membership

S = ExpenseClaim.Status
DECIDE = "expense.decide"
SOURCE, PAYMENT = "expense_claim", "expense_payment"


def paid_from(method: str) -> str:
    return A.CASH if method == PayMethod.CASH else A.BANK


@transaction.atomic
def claim(
    employee: Employee, *, actor: Membership, category: ExpenseCategory, spent_on: date,
    amount: Decimal, about: str, receipts=(),
) -> ExpenseClaim:  # fmt: skip
    employee = hold(employee)
    if not category.is_active:
        raise BusinessError("This kind of expense is not used any more.")
    if category.most is not None and amount > category.most:
        raise BusinessError(f"{category.name} claims can be up to ₹{category.most:,.2f}.")
    if spent_on > today(employee.academy):
        raise BusinessError("The day you spent it has not come yet.")
    found = ExpenseClaim.objects.create(
        academy=employee.academy, employee=employee, category=category, spent_on=spent_on,
        amount=amount, about=about,
    )  # fmt: skip
    for upload in receipts:
        files.attach(ExpenseReceipt, upload, owner={"claim": found})
    approvals.start(
        "expense", found.public_id, employee=employee, size=amount,
        summary=f"{category.name}, ₹{amount:,.2f}: {about}",
    )  # fmt: skip
    return found


def _held(claim: ExpenseClaim) -> ExpenseClaim:
    ExpenseClaim.objects.select_for_update().get(pk=claim.pk)
    rows = ExpenseClaim.objects.select_related(
        "employee__membership__user", "employee__academy", "category", "payslip__payroll"
    )
    return rows.get(pk=claim.pk)


def _log(claim: ExpenseClaim, action: str, actor: Membership, note: str = "") -> None:
    audit.record(
        f"expense.{action}", claim, actor=actor.user, academy=claim.academy, reason=note,
        after={"employee": str(claim.employee), "amount": claim.approved_amount or claim.amount},
    )  # fmt: skip


def _tell(claim: ExpenseClaim, what: str, note: str = "") -> None:
    tell_employee(
        claim.employee,
        title=f"Expense claim {what}",
        body=f"Your claim for {claim.category.name.lower()}, ₹{claim.amount:,.2f}, is {what}."
        + (f"\n\n{note}" if note else ""),
        link="/my-hr/expenses",
        button="View claim",
    )


@transaction.atomic
def approve(
    claim: ExpenseClaim, *, actor: Membership, amount: Decimal | None = None,
    with_salary: bool | None = None, note: str = "",
) -> ExpenseClaim:  # fmt: skip
    """One step. What is left out stays as an earlier step set it, or as it was asked for."""
    claim = _held(claim)
    if claim.status != S.REQUESTED:
        raise BusinessError("This claim has been decided already.")
    if amount is not None and amount > claim.amount:
        raise BusinessError("You cannot approve more than was asked for.")
    terms = {} if with_salary is None else {"with_salary": with_salary}
    if amount is not None:
        terms["amount"] = str(amount)
        before = Decimal(approvals.terms_of(claim.public_id).get("amount", claim.amount))
        if amount < before and not note:
            raise BusinessError("Say why less is approved.")
        if amount < before:
            terms["why"] = note
    is_final, terms = approvals.act(
        "expense", claim.public_id, actor=actor, approve=True, note=note, terms=terms
    )
    if not is_final:
        return claim
    amount = Decimal(terms.get("amount", claim.amount))
    with_salary, note = terms.get("with_salary", False), note or terms.get("why", "")
    claim.status, claim.approved_amount, claim.with_salary = S.APPROVED, amount, with_salary
    claim.decision_note = note
    claim.decided_by, claim.decided_at = actor.user, timezone.now()
    claim.save()
    ledger.post(
        claim.academy, day=today(claim.employee.academy), source=SOURCE, source_id=claim.public_id,
        note=f"Expense claim of {claim.employee.name}"[:200], actor=actor.user,
        lines=[(A.STAFF_EXPENSES, amount, claim.category.name), (A.CLAIMS_PAYABLE, -amount)],
    )  # fmt: skip
    _log(claim, "approved", actor, note)
    if not with_salary:
        _ask_accounts(claim, actor)
    less = f"₹{amount:,.2f} is approved. {note}".strip() if amount < claim.amount else note
    _tell(claim, "approved", less)
    return claim


@transaction.atomic
def decline(claim: ExpenseClaim, *, actor: Membership, note: str) -> ExpenseClaim:
    """Also takes back an approval, as long as it is not paid."""
    claim = _held(claim)
    if claim.status not in (S.REQUESTED, S.APPROVED):
        raise BusinessError("This claim is closed already.")
    if claim.status == S.REQUESTED:
        approvals.act("expense", claim.public_id, actor=actor, approve=False, note=note)
    else:
        not_own(claim.employee, actor, DECIDE)
    _not_in_payroll(claim)
    if claim.status == S.APPROVED:
        payouts.take_back("claim", claim.public_id, actor=actor)
        ledger.reverse(SOURCE, claim.public_id, day=today(claim.employee.academy), actor=actor.user)
    claim.status, claim.decision_note, claim.payslip = S.DECLINED, note, None
    claim.decided_by, claim.decided_at = actor.user, timezone.now()
    claim.save()
    _log(claim, "declined", actor, note)
    _tell(claim, "declined", note)
    return claim


@transaction.atomic
def withdraw(claim: ExpenseClaim, *, actor: Membership) -> ExpenseClaim:
    claim = _held(claim)
    if claim.status != S.REQUESTED:
        raise BusinessError("This claim has been decided already.")
    claim.status = S.CANCELLED
    claim.save()
    approvals.withdraw("expense", claim.public_id, actor=actor)
    _log(claim, "withdrawn", actor)
    return claim


def _ask_accounts(claim: ExpenseClaim, actor: Membership) -> None:
    payouts.ask(
        "claim", claim.public_id, actor=actor, employee=claim.employee, payee=claim.employee.name,
        about=f"{claim.category.name}: {claim.about}.", amount=claim.approved_amount,
    )  # fmt: skip


@transaction.atomic
def send(claim: ExpenseClaim, *, actor: Membership) -> ExpenseClaim:
    """One that was to go with the next salary is paid on its own after all."""
    claim = _held(claim)
    if claim.status != S.APPROVED:
        raise BusinessError("Only an approved claim can be paid.")
    _not_in_payroll(claim)
    claim.with_salary, claim.payslip = False, None
    claim.save()
    _ask_accounts(claim, actor)
    return claim


def _not_in_payroll(claim: ExpenseClaim) -> None:
    if claim.payslip and claim.payslip.payroll.status in CLOSED:
        raise BusinessError("This claim is part of an approved payroll.")


@transaction.atomic
def pay(
    claim: ExpenseClaim, *, actor: Membership, paid_on: date, method: str, ledger_from,
    reference: str = "",
) -> ExpenseClaim:  # fmt: skip
    """Only `ledger.payouts.pay` calls this."""
    claim = _held(claim)
    not_own(claim.employee, actor, "payout.pay")
    if claim.status != S.APPROVED:
        raise BusinessError("Only an approved claim can be paid.")
    _not_in_payroll(claim)
    if paid_on > today(claim.employee.academy):
        raise BusinessError("The payment date has not come yet.")
    payouts.settle(
        "claim", claim.public_id, actor=actor, paid_on=paid_on, ledger=ledger_from,
        reference=reference,
    )  # fmt: skip
    claim.status, claim.paid_on, claim.method = S.PAID, paid_on, method
    claim.reference, claim.payslip, claim.with_salary = reference, None, False
    claim.save()
    amount = claim.approved_amount
    ledger.post(
        claim.academy, day=paid_on, source=PAYMENT, source_id=claim.public_id,
        note=f"Expense claim paid to {claim.employee.name}"[:200], actor=actor.user,
        lines=[(A.CLAIMS_PAYABLE, amount), (ledger_from, -amount)],
        reference=reference,
    )  # fmt: skip
    _log(claim, "paid", actor)
    _tell(claim, "paid")
    return claim
