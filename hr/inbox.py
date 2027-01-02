"""Every kind of request through one door, for the person who has to decide."""

from rest_framework.exceptions import NotFound

from hr import approvals, expenses, leave, requests
from hr.models import (
    BOOK_KINDS,
    Approval,
    ExpenseClaim,
    LeaveRequest,
    RequestKind,
    StaffRequest,
)
from hr.rules import settings_of
from ledger import payouts, trade, vouchers
from ledger.models import Bill, Payout, Voucher
from rbac.models import Membership
from rbac.selectors import role_permissions


def request_of(approval: Approval):
    """The leave, claim, request, voucher, bill or payment that an approval is about."""
    if approval.kind in BOOK_KINDS:
        model = {"voucher": Voucher, "bill": Bill}.get(approval.kind, Payout)
        found = model.objects.filter(public_id=approval.source_id).first()
        if found is None:
            raise NotFound
        return found
    model = {"leave": LeaveRequest, "expense": ExpenseClaim}.get(approval.kind, StaffRequest)
    found = (
        model.objects.filter(public_id=approval.source_id)
        .select_related("employee__membership__user", "employee__academy")
        .first()
    )
    if found is None:
        raise NotFound
    return found


def decide(approval: Approval, *, actor: Membership, approve: bool, note: str = "", **terms):
    found = request_of(approval)
    if approval.kind in BOOK_KINDS:
        where = {"voucher": vouchers, "bill": trade}.get(approval.kind, payouts)
        return where.decide(found, actor=actor, approve=approve, note=note)
    terms = {k: v for k, v in terms.items() if v is not None}
    if approval.kind == RequestKind.LEAVE:
        return leave.decide(found, actor=actor, approve=approve, note=note)
    if approval.kind == RequestKind.EXPENSE:
        if not approve:
            return expenses.decline(found, actor=actor, note=note)
        wanted = {k: v for k, v in terms.items() if k in ("amount", "with_salary")}
        return expenses.approve(found, actor=actor, note=note, **wanted)
    wanted = {k: v for k, v in terms.items() if k in ("amount", "months", "day")}
    return requests.decide(found, actor=actor, approve=approve, note=note, **wanted)


def about(approval: Approval) -> dict:
    """What helps to decide: the leave that is left, or what the record says now."""
    found = request_of(approval)
    if approval.kind == RequestKind.VOUCHER:
        return {"voucher": found}
    if approval.kind == RequestKind.BILL:
        return {"bill": found}
    if approval.kind in BOOK_KINDS:
        claim = ExpenseClaim.objects.filter(public_id=found.source_id).first()
        bill = None if claim else Bill.objects.filter(public_id=found.source_id).first()
        files = claim.receipts if claim else bill.files if bill else None
        if files is None:
            return {}
        return {"receipts": list(files.select_related("academy")), "amount": found.amount}
    if approval.kind == RequestKind.LEAVE:
        rules = settings_of(approval.academy)
        [b] = leave.balances(found.employee, found.year, rules, [found.type])
        if not found.type.is_paid:
            return {"leave": found.type.name}
        return {"leave": found.type.name, "left": b["left"], "waiting": b["waiting"]}
    if approval.kind == RequestKind.EXPENSE:
        return {"receipts": list(found.receipts.select_related("academy")), "amount": found.amount}
    return {"request": found}


def may_see(member: Membership, source_id) -> bool:
    """Someone who was asked about a request may read all of it, and its files."""
    found = Approval.objects.filter(source_id=source_id).prefetch_related("tasks").first()
    return bool(found) and any(
        task.status != "later" and approvals.may_act(task, found, member)
        for task in found.tasks.all()
    )


def may_see_claim(member: Membership, claim: ExpenseClaim) -> bool:
    """The receipts are for who decides about the claim, and for who pays it."""
    return may_see_paid(member, claim.public_id)


def may_see_paid(member: Membership, source_id) -> bool:
    paid = Payout.objects.filter(source_id=source_id)
    return may_see(member, source_id) or (
        paid.exists()
        and (
            "payout.view" in role_permissions(member.role)
            or any(may_see(member, p.public_id) for p in paid)
        )
    )
