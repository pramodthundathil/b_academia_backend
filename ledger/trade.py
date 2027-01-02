"""Vendors, customers, bills, invoices, money received, and student fees taken into the books.

A bill is approved, posted, and then paid through `ledger.payouts` like everything else that goes
out. An invoice is posted when it is issued. Lock order: the bill, the payout, its approval, the
financial year.
"""

from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q, QuerySet, RestrictedError

from common import audit
from common.exceptions import BusinessError
from common.gst import STATE_NAMES
from courses import files
from enrollments.models import Payment
from hr import approvals
from hr.models import RequestKind
from hr.rules import tell_employee
from ledger import gst, payouts, services
from ledger.models import (
    NOT_ON_LINES,
    AccountCode,
    Bill,
    BillFile,
    BillLine,
    Books,
    JournalEntry,
    Ledger,
    Party,
    Payout,
    Receipt,
    TaxCode,
    TaxLine,
    Year,
)
from rbac.models import Membership

A, S, K = AccountCode, Bill.Status, Bill.Kind
KIND = RequestKind.BILL
EDITABLE = (S.DRAFT, S.RETURNED)
PAID_OUT, RECEIVED, FEE = "vendor_payment", "receipt", "student_fee"
INVOICE = "INV"  # what the number of an invoice begins with
DAY = timedelta(days=1)
AT_ONCE = 200  # student payments taken into the books in one go
CENT = Decimal("0.01")
PARTY_FIELDS = [
    "name", "phone", "email", "address", "gstin", "state", "pan", "terms", "note", "member",
    "is_active",
]  # fmt: skip


# --- vendors and customers ---------------------------
def save_party(party: Party, *, actor: Membership) -> Party:
    if party.gstin:
        party.state = party.gstin[:2]
    same = Party.objects.filter(kind=party.kind).exclude(pk=party.pk)
    if same.filter(name__iexact=party.name).exists():
        raise BusinessError(f"There is a {party.kind} with this name already.")
    if party.member and same.filter(member=party.member).exists():
        raise BusinessError("This student is a customer already.")
    return audit.save_and_record(party, "party", PARTY_FIELDS, actor=actor.user)


@transaction.atomic
def delete_party(party: Party, *, actor: Membership) -> None:
    audit.record("party.deleted", party, actor=actor.user, academy=party.academy)
    try:
        with transaction.atomic():
            party.delete()
    except RestrictedError:
        raise BusinessError("There are bills or invoices here. Turn it off instead.") from None


# --- bills and invoices ---------------------------
def _held(bill: Bill, *statuses: str) -> Bill:
    found = (
        Bill.objects.select_for_update(of=["self"])
        .select_related("academy", "party")
        .get(pk=bill.pk)
    )
    if statuses and found.status not in statuses:
        raise BusinessError(
            f"This {found.get_kind_display().lower()} is {found.get_status_display().lower()}."
        )
    return found


def _log(bill: Bill, what: str, actor: Membership, note: str = "", **after) -> None:
    audit.record(
        f"{bill.kind}.{what}", bill, actor=actor.user, academy=bill.academy, reason=note,
        after={"party": str(bill.party), "total": bill.total, **after},
    )  # fmt: skip


def _save(bill: Bill) -> None:
    try:
        with transaction.atomic():
            bill.save()
    except IntegrityError as error:
        if "bill_number_once" not in str(error):
            raise
        raise BusinessError(f"A bill {bill.number} of {bill.party} is here already.") from None


def _set_lines(bill: Bill, lines: list[dict]) -> None:
    bill.lines.all().delete()
    rows = [
        BillLine(
            academy=bill.academy, bill=bill,
            amount=(x["quantity"] * x["rate"]).quantize(CENT, ROUND_HALF_UP), **x,
        )
        for x in lines
    ]  # fmt: skip
    gst.work_out(bill, rows)
    BillLine.objects.bulk_create(rows)


def _work_out_again(bill: Bill) -> None:
    """The date, the party or the place changed, and with it perhaps the GST."""
    rows = list(bill.lines.select_related("tax"))
    gst.work_out(bill, rows)
    BillLine.objects.bulk_update(rows, gst.AMOUNTS)


def _words(bill: Bill) -> list[str]:
    rows = bill.lines.select_related("ledger", "tax")
    return [
        f"{x.detail} ({x.ledger}): {x.quantity} x {x.rate}" + (f", {x.tax}" if x.tax_id else "")
        for x in rows
    ]


@transaction.atomic
def create(academy, *, actor: Membership, kind: str, lines: list[dict], once=None, **data) -> Bill:
    if once and (found := Bill.objects.filter(once=once).first()):
        return found
    bill = Bill(academy=academy, once=once, kind=kind, by_user=actor.user, **data)
    _check_party(bill)
    _save(bill)
    _set_lines(bill, lines)
    bill.save()
    _log(bill, "created", actor)
    return bill


@transaction.atomic
def update(bill: Bill, *, actor: Membership, lines: list[dict] | None = None, **data) -> Bill:
    bill = _held(bill, *EDITABLE)
    before = {**audit.snapshot(bill, list(data)), "lines": _words(bill)}
    for name, value in data.items():
        setattr(bill, name, value)
    _check_party(bill)
    if lines is not None:
        _set_lines(bill, lines)
    else:
        _work_out_again(bill)
    _save(bill)
    after = {**audit.snapshot(bill, list(data)), "lines": _words(bill)}
    if before != after:
        audit.record(
            f"{bill.kind}.changed", bill, actor=actor.user, academy=bill.academy, before=before,
            after=after,
        )  # fmt: skip
    return bill


def _check_party(bill: Bill) -> None:
    wanted = Party.Kind.VENDOR if bill.kind == K.BILL else Party.Kind.CUSTOMER
    if bill.party.kind != wanted:
        raise BusinessError(f"Choose a {wanted}.")
    if bill.due_on < bill.day:
        raise BusinessError("It cannot be due before its own date.")


def _check(bill: Bill) -> list[BillLine]:
    """Everything that must be right before it can be posted."""
    lines = list(bill.lines.select_related("ledger__group", "tax"))
    if not lines or bill.total <= 0:
        raise BusinessError("Add at least one line with an amount.")
    if not bill.party.is_active:
        raise BusinessError(f"{bill.party} is not in use any more.")
    if bill.kind == K.BILL and not bill.number:
        raise BusinessError("Type the number that is on the bill.")
    for line in lines:
        ledger = line.ledger
        if not ledger.is_active:
            raise BusinessError(f"{ledger} is not in use any more.")
        if ledger.money or ledger.key in NOT_ON_LINES:
            raise BusinessError(f"{line.detail}: say what it is for, not {ledger}.")
    gst.check(bill, lines)
    if bill.day > services.today(bill.academy):
        raise BusinessError("The date has not come yet.")
    services.open_year(bill.academy, bill.day)
    return lines


def printed(bill: Bill) -> dict:
    """Both parties as they are now. A posted one keeps them, whatever changes later."""
    a, p = bill.academy, bill.party
    place = gst.states_of(bill)[1]
    return {
        "to": {"name": p.name, "address": p.address, "gstin": p.gstin, "phone": p.phone,
               "email": p.email, "state": STATE_NAMES.get(p.gstin[:2] or p.state or a.state, "")},
        "sender": {"name": a.legal_name or a.name, "address": a.billing_address,
                   "gstin": a.gstin, "state": STATE_NAMES.get(a.state, "")},
        "place": place, "place_name": STATE_NAMES.get(place, ""),
        "is_registered": gst.is_on(services.books_of(a), bill.day),
    }  # fmt: skip


def _post(bill: Bill, actor: Membership, lines: list[BillLine]) -> None:
    bill.entry = services.post(
        bill.academy, day=bill.day, source=bill.kind, source_id=bill.public_id, actor=actor.user,
        note=f"{bill.get_kind_display()} {bill.number}: {bill.party}", reference=bill.number,
        lines=gst.entry_lines(bill, lines),
    )  # fmt: skip
    bill.printed = printed(bill)
    gst.record(bill, lines)
    bill.status = S.POSTED
    bill.save()


@transaction.atomic
def submit(bill: Bill, *, actor: Membership) -> Bill:
    """A vendor's bill goes to whoever approves bills."""
    bill = _held(bill, *EDITABLE)
    if bill.kind != K.BILL:
        raise BusinessError("An invoice is issued, not sent for approval.")
    _check(bill)
    sender = payouts.employee_of(actor)
    approvals.drop_old(KIND, bill.public_id)
    bill.status, bill.decision_note = S.WAITING, ""
    bill.save()
    approvals.start(
        KIND, bill.public_id, employee=sender, size=bill.total,
        summary=f"₹{bill.total:,.2f}, bill {bill.number} of {bill.party}. {bill.note}".strip(),
    )  # fmt: skip
    _log(bill, "sent", actor)
    return bill


@transaction.atomic
def decide(bill: Bill, *, actor: Membership, approve: bool, note: str = "") -> Bill:
    """One step. The last approval posts it; a refusal sends it back to be corrected."""
    bill = _held(bill, S.WAITING)
    if approve and bill.by_user_id == actor.user_id:
        if services.books_of(bill.academy).two_people:
            raise BusinessError("You entered this bill, so someone else must approve it.")
    is_final, _ = approvals.act(KIND, bill.public_id, actor=actor, approve=approve, note=note)
    if not is_final:
        return bill
    bill.decision_note = note
    if approve:
        _post(bill, actor, _check(bill))
    else:
        bill.status = S.RETURNED
        bill.save()
    _log(bill, "posted" if approve else "returned", actor, note)
    tell_employee(
        approvals.sender_of(KIND, bill.public_id), email=False,
        link=f"/accounts/bills/{bill.public_id}",
        title=f"Bill {'approved' if approve else 'sent back'}",
        body=f"Bill {bill.number} of {bill.party} (₹{bill.total:,.2f}) is "
        + ("approved. It can be paid now." if approve else "sent back to you.")
        + (f"\n\n{note}" if note else ""),
    )  # fmt: skip
    return bill


@transaction.atomic
def issue(invoice: Bill, *, actor: Membership) -> Bill:
    """Give an invoice its number and post it. Numbers have no gaps in a financial year."""
    invoice = _held(invoice, *EDITABLE)
    if invoice.kind != K.INVOICE:
        raise BusinessError("A bill is sent for approval, not issued.")
    lines = _check(invoice)
    _, year = services.open_year(invoice.academy, invoice.day)  # locked until this is saved
    number = year.numbers.get("invoice", 0) + 1
    year.numbers["invoice"] = number
    year.save(update_fields=["numbers", "updated_at"])
    invoice.number = f"{INVOICE}/{year.label}/{number:04d}"
    if len(invoice.number) > gst.NUMBER_LENGTH:
        raise BusinessError("Invoice numbers of this year are used up. GST allows 16 characters.")
    _post(invoice, actor, lines)
    _log(invoice, "issued", actor)
    return invoice


@transaction.atomic
def cancel(bill: Bill, *, actor: Membership, note: str) -> Bill:
    """It stays in the list with the reason. What was posted is undone by an opposite entry."""
    bill = _held(bill, *EDITABLE, S.WAITING, S.POSTED)
    if bill.status == S.WAITING:
        approvals.withdraw(KIND, bill.public_id, actor=actor)
    if bill.status == S.POSTED:
        if bill.paid:
            raise BusinessError("Money was paid for this already, so it cannot be cancelled.")
        if bill.kind == K.BILL:
            payouts.check_free(Payout.Kind.VENDOR, bill.public_id)
        gst.undo(bill=bill)
        day = services.today(bill.academy)
        services.reverse(bill.kind, bill.public_id, day=day, actor=actor.user)
    bill.status, bill.decision_note = S.CANCELLED, note
    bill.save()
    _log(bill, "cancelled", actor, note)
    return bill


def add_file(bill: Bill, upload) -> BillFile:
    if bill.status == S.CANCELLED:
        raise BusinessError("This is cancelled.")
    return files.attach(BillFile, upload, owner={"bill": bill})


@transaction.atomic
def remove_file(bill: Bill, file: BillFile) -> None:
    _held(bill, *EDITABLE)
    file.delete()
    transaction.on_commit(lambda: files.delete_files([file]))


# --- paying a vendor ---------------------------
@transaction.atomic
def ask_payment(bill: Bill, *, actor: Membership, amount: Decimal) -> Payout:
    """All of a bill or a part. It waits for approval like every payment."""
    bill = _held(bill, S.POSTED)
    if bill.kind != K.BILL:
        raise BusinessError("Only a vendor's bill is paid.")
    if amount > bill.left:
        raise BusinessError(f"Only ₹{bill.left:,.2f} is left to pay.")
    return payouts.ask(
        Payout.Kind.VENDOR, bill.public_id, actor=actor, payee=bill.party.name, amount=amount,
        about=f"Bill {bill.number}, {bill.note}".strip(", ") + ".",
    )  # fmt: skip


@transaction.atomic
def pay(
    bill: Bill, *, actor: Membership, payout: Payout, paid_on: date, ledger_from: Ledger,
    reference: str, method: str,
) -> None:  # fmt: skip
    """Called by `payouts.pay`. Nothing is paid without its approval."""
    bill = _held(bill, S.POSTED)
    if not bill.day <= paid_on <= services.today(bill.academy):
        raise BusinessError("The date must be between the date of the bill and today.")
    payout = payouts.settle(
        Payout.Kind.VENDOR, bill.public_id, actor=actor, paid_on=paid_on, ledger=ledger_from,
        reference=reference,
    )  # fmt: skip
    bill.paid += payout.amount
    bill.save()
    services.post(
        bill.academy, day=paid_on, source=PAID_OUT, source_id=payout.public_id, actor=actor.user,
        note=f"Paid to {bill.party} for bill {bill.number}", reference=reference,
        lines=[
            (A.VENDORS, payout.amount, bill.party.name),
            (ledger_from, -payout.amount, bill.number),
        ],
    )  # fmt: skip


# --- money received ---------------------------
@transaction.atomic
def receive(
    invoice: Bill, *, actor: Membership, amount: Decimal, received_on: date, ledger: Ledger,
    reference: str = "", once=None,
) -> Receipt:  # fmt: skip
    invoice = _held(invoice)
    if once and (found := Receipt.objects.filter(once=once).first()):
        return found
    if invoice.kind != K.INVOICE or invoice.status != S.POSTED:
        raise BusinessError("Issue the invoice first.")
    if amount > invoice.left:
        raise BusinessError(f"Only ₹{invoice.left:,.2f} is left to receive.")
    if not ledger.money or not ledger.is_active:
        raise BusinessError("Choose the cash or bank account it came into.")
    if not invoice.day <= received_on <= services.today(invoice.academy):
        raise BusinessError("The date must be between the date of the invoice and today.")
    receipt = Receipt.objects.create(
        academy=invoice.academy, invoice=invoice, amount=amount, received_on=received_on,
        ledger=ledger, reference=reference, once=once, by_user=actor.user,
    )  # fmt: skip
    receipt.entry = services.post(
        invoice.academy, day=received_on, source=RECEIVED, source_id=receipt.public_id,
        note=f"Received from {invoice.party} for {invoice.number}", reference=reference,
        actor=actor.user,
        lines=[
            (ledger, amount, invoice.number), (A.CUSTOMERS, -amount, invoice.party.name),
        ],
    )  # fmt: skip
    receipt.save()
    invoice.paid += amount
    invoice.save()
    audit.record(
        "receipt.recorded", receipt, actor=actor.user, academy=invoice.academy,
        after={"amount": amount, "invoice": invoice.number, "into": ledger},
    )  # fmt: skip
    return receipt


@transaction.atomic
def undo_receipt(receipt: Receipt, *, actor: Membership, note: str) -> Receipt:
    """Such as a cheque that bounced, or one typed by mistake."""
    invoice = _held(receipt.invoice)
    receipt = (
        Receipt.objects.select_for_update(of=["self"]).select_related("academy").get(pk=receipt.pk)
    )
    if receipt.undone_note:
        raise BusinessError("This is undone already.")
    day = services.today(receipt.academy)
    services.reverse(RECEIVED, receipt.public_id, day=day, actor=actor.user)
    receipt.undone_note = note
    receipt.save()
    invoice.paid -= receipt.amount
    invoice.save()
    audit.record(
        "receipt.undone", receipt, actor=actor.user, academy=receipt.academy, reason=note,
        after={"amount": receipt.amount, "invoice": invoice.number},
    )  # fmt: skip
    return receipt


# --- student fees ---------------------------
def _start_of(day: date, academy) -> datetime:
    return datetime.combine(day, time.min, ZoneInfo(academy.timezone))


def student_payments(academy) -> QuerySet:
    """What students paid for courses, and whether it is in the books."""
    entry = JournalEntry.objects.filter(
        source=FEE, source_id=OuterRef("public_id"), reverses=None, reversed_by=None
    )
    return Payment.objects.filter(currency=academy.currency).annotate(in_books=Exists(entry))


def course_of(payment: Payment) -> str:
    e = payment.enrollment
    return e.course.title if e.course else e.course_title


def fee_states(academy) -> dict[str, Q]:
    """Those before the books began belong in the opening balances."""
    began = _start_of(services.books_of(academy).starts_on, academy)
    return {
        "missing": Q(in_books=False, paid_at__gte=began),
        "posted": Q(in_books=True),
        "before": Q(in_books=False, paid_at__lt=began),
    }


def post_fees(
    academy, *, actor: Membership, until: date, bank: Ledger, cash: Ledger, income: Ledger,
    tax: TaxCode | None = None,
) -> dict:  # fmt: skip
    """Take the students' payments up to a day into the books, oldest first. Only when someone
    asks: nothing of the past is posted by itself. Asking twice posts nothing twice."""
    for ledger, money in ((bank, "bank"), (cash, "cash")):
        if ledger.money != money or not ledger.is_active:
            raise BusinessError("Choose a bank account and a cash ledger.")
    if income.group.kind != "income" or not income.is_active:
        raise BusinessError("Choose a ledger of income for the fees.")
    if until > services.today(academy):
        raise BusinessError("This day has not come yet.")
    books = services.books_of(academy)
    zone = ZoneInfo(academy.timezone)
    rows = student_payments(academy).filter(
        fee_states(academy)["missing"],
        paid_at__lt=_start_of(until, academy) + DAY,
    )
    # Days that are locked or closed are left as they are, and counted.
    shut = Q(pk=None)
    if books.locked_until:
        shut |= Q(paid_at__lt=_start_of(books.locked_until, academy) + DAY)
    for year in Year.objects.exclude(closed_at=None):
        shut |= Q(
            paid_at__gte=_start_of(year.first, academy),
            paid_at__lt=_start_of(year.last, academy) + DAY,
        )
    if books.gst_from and (opened := gst.first_open(books)) > books.gst_from:
        shut |= Q(  # its GST is settled
            paid_at__gte=_start_of(books.gst_from, academy), paid_at__lt=_start_of(opened, academy)
        )
    todo = rows.exclude(shut).order_by("paid_at", "id")
    amount, done, counted = Decimal(0), 0, []
    with transaction.atomic():
        # One at a time for each academy, so that two people pressing at once post each once.
        books = Books.objects.select_for_update().select_related("academy").get(pk=books.pk)
        for p in todo.select_related("enrollment__student__user", "enrollment__course")[:AT_ONCE]:
            into = cash if p.method == Payment.Method.CASH else bank
            student = p.enrollment.student.user.full_name
            day = p.paid_at.astimezone(zone).date()
            found = gst.fee_lines(books, day, p.amount, tax)
            lines = [(into, p.amount, p.get_method_display())]
            if found:
                lines += [(income, -found.taxable, student), (A.OUT_CGST, -found.cgst, student),
                          (A.OUT_SGST, -found.sgst, student)]  # fmt: skip
            else:
                lines.append((income, -p.amount, student))
            entry = services.post(
                academy, day=day, source=FEE, source_id=p.public_id,
                note=f"Fee of {student}: {course_of(p)}", reference=p.reference,
                actor=actor.user, lines=lines,
            )  # fmt: skip
            if found:
                counted.append(gst.fee_record(books, p, entry, day, tax, found, student))
            amount, done = amount + p.amount, done + 1
        TaxLine.objects.bulk_create(counted)
        if done:
            audit.record(
                "books.fees_posted", books, actor=actor.user, academy=academy,
                after={"payments": done, "amount": amount, "until": until},
            )  # fmt: skip
    left, closed = todo.count(), rows.filter(shut).count()
    return {"posted": done, "amount": amount, "left": left, "shut": closed}


def without_gst(academy) -> int:
    """Fees and invoices since the registration that are in the books without any GST."""
    books = services.books_of(academy)
    zone_start = _start_of(books.gst_from, academy)
    fees = student_payments(academy).filter(in_books=True, paid_at__gte=zone_start)
    counted = TaxLine.objects.filter(is_undone=False)
    missing = fees.exclude(pk__in=counted.exclude(fee=None).values("fee"))
    bills = Bill.objects.filter(kind=K.INVOICE, status=S.POSTED, day__gte=books.gst_from)
    return missing.count() + bills.exclude(tax_lines__is_undone=False).count()


@transaction.atomic
def undo_fee(payment: Payment, *, actor: Membership, note: str) -> None:
    """Take a student's payment out of the books again, such as one added without its GST. What the
    student paid stays as it is, and it can be added again."""
    payment = Payment.objects.select_for_update(of=["self"]).get(pk=payment.pk)
    entry = services.current(FEE, payment.public_id)
    if entry is None:
        raise BusinessError("This payment is not in the books.")
    gst.undo(fee=payment)
    # On its own day, so that no month shows money that was never there.
    services.reverse(FEE, payment.public_id, day=entry.date, actor=actor.user)
    audit.record(
        "books.fee_undone", services.books_of(payment.academy), actor=actor.user,
        academy=payment.academy, reason=note, after={"entry": entry.code, "amount": payment.amount},
    )  # fmt: skip


# --- lists ---------------------------
def bill_states(academy) -> dict[str, Q]:
    """For rows that carry `owed`, what is left of each."""
    now = services.today(academy)
    owed = Q(status=S.POSTED, owed__gt=0)
    return {
        "draft": Q(status__in=EDITABLE),
        "waiting": Q(status=S.WAITING),
        "open": owed,
        "overdue": owed & Q(due_on__lt=now),
        "paid": Q(status=S.POSTED, owed=0),
        "cancelled": Q(status=S.CANCELLED),
    }
