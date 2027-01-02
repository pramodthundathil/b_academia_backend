"""Payments that HR asks for, and those of vendors' bills. Accounts approves each in the steps
the academy chose, then pays.

HR's own functions still record what paying means for a payroll or a claim. They call `settle`,
which refuses unless Accounts has approved, so there is no way around it. Lock order: the HR record,
the payout, its approval.
"""

from datetime import date
from decimal import Decimal

from django.db import transaction

from common import audit
from common.exceptions import BusinessError
from hr import approvals
from hr.models import Employee, RequestKind
from hr.rules import tell_employee, who_can
from hr.selectors import own_employee
from ledger import services
from ledger.models import Bill, Ledger, Payout
from notifications.models import Notification
from notifications.services import tell
from rbac.models import Membership

K, S = Payout.Kind, Payout.Status
APPROVAL = {
    K.SALARY: RequestKind.PAY_SALARY,
    K.CLAIM: RequestKind.PAY_CLAIM,
    K.LOAN: RequestKind.PAY_LOAN,
    K.SETTLEMENT: RequestKind.PAY_EXIT,
    K.GRATUITY: RequestKind.PAY_EXIT,
    K.VENDOR: RequestKind.PAY_VENDOR,
}
# Who in HR may ask for each again, after Accounts declined it.
ASKS = {
    K.SALARY: "payroll.run", K.CLAIM: "expense.decide", K.LOAN: "loan.manage",
    K.SETTLEMENT: "payroll.pay", K.GRATUITY: "payroll.pay", K.VENDOR: "bill.manage",
}  # fmt: skip
# The others are taken back by undoing what HR decided.
CAN_TAKE_BACK = [K.SETTLEMENT, K.GRATUITY, K.VENDOR]
PAGE = "/accounts/payments"


def _log(payout: Payout, what: str, actor: Membership, note: str = "", **after) -> None:
    audit.record(
        f"payout.{what}", payout, actor=actor.user, academy=payout.academy, reason=note,
        after={"amount": payout.amount, **after},
    )  # fmt: skip


def _newest(kind: str, source_id) -> Payout | None:
    """Locked. The open one if there is one, or else the last."""
    return (
        Payout.objects.select_for_update(of=["self"])
        .select_related("academy")
        .filter(kind=kind, source_id=source_id)
        .order_by("-id")
        .first()
    )


def employee_of(member: Membership) -> Employee:
    """Every request has a sender in HR. Whoever signs in as staff has a record there already."""
    from hr.people import employ

    return own_employee(member) or employ(member)


@transaction.atomic
def ask(
    kind: str, source_id, *, actor: Membership, payee: str, about: str, amount: Decimal,
    employee: Employee | None = None, data: dict | None = None,
) -> Payout:  # fmt: skip
    """`employee` is whose money it is, when they should hear about each step."""
    found = _newest(kind, source_id)
    if found and found.status in Payout.OPEN:
        raise BusinessError("This is with Accounts already.")
    employee = employee or employee_of(actor)
    payout = Payout.objects.create(
        academy=actor.academy, kind=kind, source_id=source_id, payee=payee[:150],
        about=about[:300], amount=amount, asked_by=actor.user, data=data or {},
    )  # fmt: skip
    approvals.start(
        APPROVAL[kind], payout.public_id, employee=employee, size=amount,
        summary=f"₹{amount:,.2f} to {payee}. {about}",
    )  # fmt: skip
    _log(payout, "asked", actor)
    return payout


def state_of(kind: str, source_id) -> str:
    found = Payout.objects.filter(kind=kind, source_id=source_id).order_by("-id").first()
    return found.status if found else ""


@transaction.atomic
def take_back(kind: str, source_id, *, actor: Membership) -> None:
    """HR changes its mind. Once Accounts has approved, Accounts has to let go of it first."""
    payout = _newest(kind, source_id)
    if payout is None or payout.status not in Payout.OPEN:
        return
    if payout.status == S.APPROVED:
        raise BusinessError("Accounts has approved this payment. Ask them to decline it first.")
    approvals.withdraw(APPROVAL[kind], payout.public_id, actor=actor)
    payout.status = S.CANCELLED
    payout.save()
    _log(payout, "taken_back", actor)


def check_free(kind: str, source_id) -> None:
    """Nothing about it may change while it is with Accounts."""
    if state_of(kind, source_id) in Payout.OPEN:
        raise BusinessError("This is with Accounts. Take it back before you change it.")


@transaction.atomic
def ask_again(payout: Payout, *, actor: Membership) -> Payout:
    last = _newest(payout.kind, payout.source_id)
    if last.pk != payout.pk or payout.status != S.DECLINED:
        raise BusinessError("Only the last declined payment can be sent again.")
    if payout.kind == K.SETTLEMENT:  # its lines may have changed since
        from hr import settlement

        settlement.send(Employee.objects.get(public_id=payout.source_id), actor=actor)
        return _newest(payout.kind, payout.source_id)
    if not _still_due(payout):
        raise BusinessError("This changed meanwhile, so it cannot be sent again.")
    first = approvals.sender_of(APPROVAL[payout.kind], payout.public_id)
    return ask(
        payout.kind, payout.source_id, actor=actor, payee=payout.payee, about=payout.about,
        amount=payout.amount, employee=first, data=payout.data,
    )  # fmt: skip


def _still_due(payout: Payout) -> bool:
    from hr.models import ExpenseClaim, Gratuity, Loan, Payroll

    here = {"public_id": payout.source_id}
    if payout.kind == K.VENDOR:
        bill = Bill.objects.filter(**here, status="posted").first()
        return bill is not None and payout.amount <= bill.left
    if payout.kind == K.GRATUITY:
        return not Gratuity.objects.filter(employee__public_id=payout.source_id).exists()
    if payout.kind == K.LOAN:
        return Loan.objects.filter(**here, paid_on=None).exists()
    if payout.kind == K.SALARY:
        return Payroll.objects.filter(**here, status="approved").exists()
    return ExpenseClaim.objects.filter(**here, status="approved", with_salary=False).exists()


# --- what Accounts does ---------------------------
def _held(payout: Payout, *statuses: str) -> Payout:
    found = (
        Payout.objects.select_for_update(of=["self"]).select_related("academy").get(pk=payout.pk)
    )
    if found.status not in statuses:
        raise BusinessError(f"This payment is {found.get_status_display().lower()}.")
    return found


def _tell(payout: Payout, title: str, note: str = "", link: str = "") -> None:
    """Whoever asked for it, and whose money it is."""
    body = f"{payout.about} ₹{payout.amount:,.2f} to {payout.payee}." + (
        f"\n\n{note}" if note else ""
    )
    person = approvals.sender_of(APPROVAL[payout.kind], payout.public_id)
    own = person.membership
    tell_employee(
        person, email=False, title=title, body=body,
        link=approvals.own_page(APPROVAL[payout.kind]),
    )  # fmt: skip
    tell(
        approvals.active()
        .filter(user=payout.asked_by_id)
        .exclude(pk=own.pk if own else None)
        .select_related("user"),
        academy_id=payout.academy_id, kind=Notification.Kind.HR, email=False, title=title,
        body=body, link=link or HR_PAGE[payout.kind],
    )  # fmt: skip


HR_PAGE = {
    K.SALARY: "/hr/payroll", K.CLAIM: "/hr/expenses", K.LOAN: "/hr/loans",
    K.SETTLEMENT: "/hr/leaving", K.GRATUITY: "/hr/gratuity", K.VENDOR: "/accounts/bills",
}  # fmt: skip


@transaction.atomic
def decide(payout: Payout, *, actor: Membership, approve: bool, note: str = "") -> Payout:
    payout = _held(payout, S.WAITING)
    if approve and payout.asked_by_id == actor.user_id:
        if services.books_of(payout.academy).two_people:
            raise BusinessError("You asked for this payment, so someone else must approve it.")
    is_final, _ = approvals.act(
        APPROVAL[payout.kind], payout.public_id, actor=actor, approve=approve, note=note
    )
    if not is_final:
        return payout
    payout.status, payout.decision_note = S.APPROVED if approve else S.DECLINED, note
    payout.save()
    _log(payout, "approved" if approve else "declined", actor, note)
    what = payout.get_kind_display()
    _tell(payout, f"{what}: Accounts {'approved' if approve else 'declined'} the payment", note)
    if approve:
        tell(
            who_can("payout.pay").exclude(pk=actor.pk),
            academy_id=payout.academy_id, kind=Notification.Kind.HR, email=False,
            title=f"To pay: {payout.payee}", body=f"{payout.about} ₹{payout.amount:,.2f}.",
            link=f"{PAGE}?show=approved",
        )  # fmt: skip
    return payout


@transaction.atomic
def let_go(payout: Payout, *, actor: Membership, note: str) -> Payout:
    """Accounts takes back its own approval, as long as nothing is paid."""
    payout = _held(payout, S.APPROVED)
    payout.status, payout.decision_note = S.DECLINED, note
    payout.save()
    _log(payout, "declined", actor, note)
    _tell(payout, f"{payout.get_kind_display()}: Accounts declined the payment", note)
    return payout


def settle(
    kind: str, source_id, *, actor: Membership, paid_on: date, ledger: Ledger, reference: str
) -> Payout:
    """Called by HR while it records a payment. Without an approval nothing is paid."""
    payout = _newest(kind, source_id)
    if payout is None or payout.status != S.APPROVED:
        raise BusinessError("Accounts has not approved this payment.")
    payout.status, payout.paid_on, payout.paid_from = S.PAID, paid_on, ledger
    payout.reference, payout.paid_by = reference, actor.user
    payout.save()
    _log(payout, "paid", actor, paid_on=paid_on, paid_from=ledger, reference=reference)
    return payout


def pay(
    payout: Payout, *, actor: Membership, paid_on: date, ledger: Ledger, method: str,
    reference: str = "",
) -> Payout:  # fmt: skip
    """Record that the money went out. It is sent from the academy's own bank."""
    from hr import expenses, loans, payroll, settlement
    from hr.models import ExpenseClaim, Loan, Payroll
    from ledger import trade

    if payout.status == S.PAID:
        raise BusinessError("This is paid already.")
    if payout.status != S.APPROVED:
        raise BusinessError("Accounts has not approved this payment.")
    if not ledger.money or not ledger.is_active:
        raise BusinessError("Choose the cash or bank ledger it is paid from.")
    if (ledger.money == Ledger.Money.CASH) != (method == "cash"):
        raise BusinessError("The way it is paid does not fit the ledger it is paid from.")
    how = {
        "actor": actor, "paid_on": paid_on, "method": method, "reference": reference,
        "ledger_from": ledger,
    }  # fmt: skip
    model = {
        K.SALARY: Payroll, K.CLAIM: ExpenseClaim, K.LOAN: Loan, K.VENDOR: Bill,
    }.get(payout.kind, Employee)  # fmt: skip
    source = model.objects.get(public_id=payout.source_id)
    if payout.kind == K.GRATUITY:
        payroll.pay_gratuity(source, amount=payout.amount, note=payout.data.get("note", ""), **how)
    elif payout.kind == K.VENDOR:
        trade.pay(source, payout=payout, **how)
    else:
        {
            K.SALARY: payroll.mark_paid, K.CLAIM: expenses.pay, K.LOAN: loans.pay_out,
            K.SETTLEMENT: settlement.pay,
        }[payout.kind](source, **how)  # fmt: skip
    payout.refresh_from_db()
    return payout


# --- reading ---------------------------
def attach(kind: str, rows: list, key=lambda row: row.public_id) -> list:
    """Put the last payment request of each HR record on it, with a few queries for all."""
    found = {}
    for payout in (
        Payout.objects.filter(kind=kind, source_id__in=[key(r) for r in rows])
        .select_related("paid_from")
        .order_by("id")
    ):
        found[payout.source_id] = payout  # the last one wins
    approvals.attach(list(found.values()))
    for row in rows:
        row.payout = found.get(key(row))
    return rows


def _fact(name: str, value) -> dict:
    kind = "amount" if isinstance(value, Decimal) else "day" if isinstance(value, date) else "text"
    return {"label": name, "kind": kind, "value": str(value)}


def details(payout: Payout) -> dict:
    """What the payment is made of, in words and amounts, and what is posted about it. Salaries
    show only their sums: who earns what stays in HR."""
    from hr import payroll
    from hr.models import ExpenseClaim, Gratuity, Loan, Payroll, Settlement

    facts, receipts, ids = [], [], [payout.source_id, payout.public_id]
    here = {"public_id": payout.source_id}
    if payout.kind == K.SALARY and (run := Payroll.objects.filter(**here).first()):
        t = payroll.totals(run)
        facts = [
            ("Pay before deductions", t["gross"]), ("Employee PF", -t["pf_employee"]),
            ("Employee ESI", -t["esi_employee"]), ("Income tax (TDS)", -t["tds"]),
            ("Professional tax", -t["pt"]), ("Advances and loans taken back", -t["loans"]),
            ("Other deductions", -t["other_deductions"]),
            ("Expense claims paid with it", t["reimbursed"]),
        ]  # fmt: skip
    elif payout.kind == K.CLAIM:
        claim = ExpenseClaim.objects.filter(**here).select_related("category").first()
        if claim:
            facts = [("Kind of expense", claim.category.name), ("What for", claim.about),
                     ("Spent on", claim.spent_on), ("Claimed", claim.amount)]  # fmt: skip
            receipts = list(claim.receipts.select_related("academy"))
    elif payout.kind == K.LOAN and (loan := Loan.objects.filter(**here).first()):
        facts = [("Taken back each month", loan.instalment), ("From", f"{loan.starts_on:%B %Y}"),
                 ("Reason", loan.note)]  # fmt: skip
    elif payout.kind == K.SETTLEMENT:
        found = Settlement.objects.filter(employee__public_id=payout.source_id).first()
        if found:
            ids.append(found.public_id)
            facts = [
                (x.name, x.amount if x.kind == "earning" else -x.amount) for x in found.lines.all()
            ]
    elif payout.kind == K.GRATUITY:
        ids += Gratuity.objects.filter(employee__public_id=payout.source_id).values_list(
            "public_id", flat=True
        )
    elif payout.kind == K.VENDOR:
        bill = Bill.objects.filter(**here).select_related("party").first()
        if bill:
            facts = [("Bill number", bill.number), ("Bill date", bill.day), ("Due", bill.due_on),
                     ("Bill total", bill.total), ("Paid until now", bill.paid)]  # fmt: skip
            receipts = list(bill.files.select_related("academy"))
    return {
        # A zero says nothing, and neither does an empty reason.
        "facts": [_fact(name, value) for name, value in facts if value],
        "receipts": receipts,
        "source_ids": ids,
    }
