"""Vouchers that people type: draft, approval, posted. A posted one is only ever reversed."""

from datetime import date
from decimal import Decimal

from django.db import transaction

from common import audit
from common.exceptions import BusinessError
from courses import files
from hr import approvals
from hr.models import RequestKind
from hr.rules import tell_employee
from ledger import services
from ledger.models import EntryType, Voucher, VoucherFile, VoucherLine
from ledger.payouts import employee_of
from rbac.models import Membership

S, T = Voucher.Status, EntryType
SOURCE, KIND = "voucher", RequestKind.VOUCHER
EDITABLE = (S.DRAFT, S.RETURNED)


def _held(voucher: Voucher, *statuses: str) -> Voucher:
    found = (
        Voucher.objects.select_for_update(of=["self"]).select_related("academy").get(pk=voucher.pk)
    )
    if statuses and found.status not in statuses:
        raise BusinessError(f"This voucher is {found.get_status_display().lower()}.")
    return found


def _log(voucher: Voucher, what: str, actor: Membership, note: str = "", **after) -> None:
    audit.record(
        f"voucher.{what}", voucher, actor=actor.user, academy=voucher.academy, reason=note,
        after={"total": voucher.total, **after},
    )  # fmt: skip


def _set_lines(voucher: Voucher, lines: list[dict]) -> None:
    voucher.lines.all().delete()
    VoucherLine.objects.bulk_create(
        VoucherLine(academy=voucher.academy, voucher=voucher, **line) for line in lines
    )
    voucher.total = sum((x.get("debit") or Decimal(0) for x in lines), Decimal(0))


def _words(voucher: Voucher) -> list[str]:
    return [
        f"{x.ledger}: {'debit' if x.debit else 'credit'} {x.debit or x.credit}"
        for x in voucher.lines.select_related("ledger")
    ]


@transaction.atomic
def create(
    academy, *, actor: Membership, type: str, day: date, note: str, lines: list[dict],
    reference: str = "", once=None, corrects: Voucher | None = None,
) -> Voucher:  # fmt: skip
    if once:
        voucher, is_new = Voucher.objects.get_or_create(
            academy=academy, once=once,
            defaults={
                "type": type, "day": day, "note": note, "reference": reference,
                "corrects": corrects, "by_user": actor.user,
            },
        )  # fmt: skip
        if not is_new:
            return voucher
    else:
        voucher = Voucher.objects.create(
            academy=academy, type=type, day=day, note=note, reference=reference,
            corrects=corrects, by_user=actor.user,
        )  # fmt: skip
    _set_lines(voucher, lines)
    voucher.save()
    _log(voucher, "created", actor)
    return voucher


@transaction.atomic
def update(voucher: Voucher, *, actor: Membership, lines=None, **data) -> Voucher:
    voucher = _held(voucher, *EDITABLE)
    before = {**audit.snapshot(voucher, list(data)), "lines": _words(voucher)}
    for name, value in data.items():
        setattr(voucher, name, value)
    if lines is not None:
        _set_lines(voucher, lines)
    voucher.save()
    after = {**audit.snapshot(voucher, list(data)), "lines": _words(voucher)}
    if before != after:
        audit.record(
            "voucher.changed", voucher, actor=actor.user, academy=voucher.academy,
            before=before, after=after,
        )  # fmt: skip
    return voucher


def add_file(voucher: Voucher, upload) -> VoucherFile:
    if voucher.status not in EDITABLE:
        raise BusinessError("Files can be added only before the voucher is sent for approval.")
    return files.attach(VoucherFile, upload, owner={"voucher": voucher})


@transaction.atomic
def remove_file(voucher: Voucher, file: VoucherFile) -> None:
    _held(voucher, *EDITABLE)
    file.delete()
    transaction.on_commit(lambda: files.delete_files([file]))


def check(voucher: Voucher) -> list[VoucherLine]:
    """Everything that must be right before it can be posted."""
    lines = list(voucher.lines.select_related("ledger"))
    if len(lines) < 2:
        raise BusinessError("A voucher needs at least one debit and one credit.")
    debit, credit = sum(x.debit for x in lines), sum(x.credit for x in lines)
    if debit != credit:
        raise BusinessError(
            f"Debit is {debit:,.2f} and credit is {credit:,.2f}. They must be equal."
        )
    if off := next((x.ledger for x in lines if not x.ledger.is_active), None):
        raise BusinessError(f"{off.name} is not in use any more.")
    if voucher.day > services.today(voucher.academy):
        raise BusinessError("The date has not come yet.")
    paid = any(x.credit for x in lines if x.ledger.money)
    got = any(x.debit for x in lines if x.ledger.money)
    if voucher.type == T.CONTRA and not all(x.ledger.money for x in lines):
        raise BusinessError("A contra only moves money between cash and bank ledgers.")
    if voucher.type == T.JOURNAL and (paid or got):
        raise BusinessError("Cash and bank need a payment, receipt or contra voucher.")
    if voucher.type == T.PAYMENT and (got or not paid):
        raise BusinessError("In a payment, cash or bank is on the credit side only.")
    if voucher.type == T.RECEIPT and (paid or not got):
        raise BusinessError("In a receipt, cash or bank is on the debit side only.")
    services.open_year(voucher.academy, voucher.day)
    return lines


@transaction.atomic
def submit(voucher: Voucher, *, actor: Membership) -> Voucher:
    voucher = _held(voucher, *EDITABLE)
    check(voucher)
    sender = employee_of(actor)
    approvals.drop_old(KIND, voucher.public_id)
    voucher.status, voucher.decision_note = S.WAITING, ""
    voucher.save()
    approvals.start(
        KIND, voucher.public_id, employee=sender, size=voucher.total,
        summary=f"{voucher.get_type_display()} of ₹{voucher.total:,.2f}: {voucher.note}",
    )  # fmt: skip
    _log(voucher, "sent", actor)
    return voucher


@transaction.atomic
def decide(voucher: Voucher, *, actor: Membership, approve: bool, note: str = "") -> Voucher:
    """One step. The last approval posts it; a refusal sends it back to be corrected."""
    voucher = _held(voucher, S.WAITING)
    if approve and voucher.by_user_id == actor.user_id:
        if services.books_of(voucher.academy).two_people:
            raise BusinessError("You made this voucher, so someone else must approve it.")
    is_final, _ = approvals.act(KIND, voucher.public_id, actor=actor, approve=approve, note=note)
    if not is_final:
        return voucher
    voucher.decision_note = note
    if approve:
        _post(voucher, actor)
    else:
        voucher.status = S.RETURNED
        voucher.save()
    _log(voucher, "posted" if approve else "returned", actor, note)
    sender = approvals.sender_of(KIND, voucher.public_id)
    number = f" as {voucher.entry}" if approve else ""
    tell_employee(
        sender, email=False, link=f"/accounts/vouchers/{voucher.public_id}",
        title=f"Voucher {'posted' if approve else 'sent back'}",
        body=f"{voucher.note} (₹{voucher.total:,.2f}) is "
        + (f"posted{number}." if approve else "sent back to you.")
        + (f"\n\n{note}" if note else ""),
    )  # fmt: skip
    return voucher


def _post(voucher: Voucher, actor: Membership) -> None:
    from ledger import bank  # it makes vouchers itself

    lines = check(voucher)
    voucher.entry = services.post(
        voucher.academy, day=voucher.day, source=SOURCE, source_id=voucher.public_id,
        note=voucher.note, reference=voucher.reference, actor=actor.user, type=voucher.type,
        lines=[(x.ledger, x.debit - x.credit, x.detail) for x in lines],
    )  # fmt: skip
    voucher.status = S.POSTED
    voucher.save()
    bank.voucher_posted(voucher)


@transaction.atomic
def cancel(voucher: Voucher, *, actor: Membership, note: str) -> Voucher:
    """One that is not posted. It stays in the list, with the reason."""
    voucher = _held(voucher, *EDITABLE, S.WAITING)
    if voucher.status == S.WAITING:
        approvals.withdraw(KIND, voucher.public_id, actor=actor)
    voucher.status, voucher.decision_note = S.CANCELLED, note
    voucher.save()
    _log(voucher, "cancelled", actor, note)
    return voucher


@transaction.atomic
def reverse(voucher: Voucher, *, actor: Membership, note: str) -> Voucher:
    voucher = _held(voucher, S.POSTED)
    day = services.today(voucher.academy)
    undo = services.reverse(SOURCE, voucher.public_id, day=day, actor=actor.user)
    voucher.status, voucher.decision_note = S.REVERSED, note
    voucher.save()
    _log(voucher, "reversed", actor, note, by=undo.code)
    return voucher


def correct(voucher: Voucher, *, actor: Membership) -> Voucher:
    """A new draft with the same lines, to take the place of one that was reversed."""
    if voucher.status not in (S.REVERSED, S.CANCELLED):
        raise BusinessError("Reverse it first. Then a corrected one can take its place.")
    return create(
        voucher.academy, actor=actor, type=voucher.type, day=voucher.day, note=voucher.note,
        reference=voucher.reference, corrects=voucher,
        lines=[
            {"ledger": x.ledger, "debit": x.debit, "credit": x.credit, "detail": x.detail}
            for x in voucher.lines.select_related("ledger")
        ],
    )  # fmt: skip
