"""GST of bills, invoices and student fees: working it out, what the returns count, and settling a
month or a quarter.

`TaxLine` is what the returns are made of. It is written when something is posted and keeps the
parties as they were. Lock order: the bill, the settings (`Books`), the financial year.
"""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, F, Max, Min, Q, RestrictedError, Sum
from django.db.models.functions import Coalesce

from common import audit
from common.dates import add_months
from common.exceptions import BusinessError
from common.gst import OUTSIDE_INDIA, STATE_NAMES, calculate, set_off
from ledger import services
from ledger.models import (
    INPUT,
    OUTPUT,
    AccountCode,
    Bill,
    BillLine,
    Books,
    GstReturn,
    JournalLine,
    TaxCode,
    TaxLine,
)
from rbac.models import Membership

A, K, SALE, PURCHASE = AccountCode, TaxCode.Kind, TaxLine.Side.SALE, TaxLine.Side.PURCHASE
ZERO = Decimal(0)
HEADS = ("cgst", "sgst", "igst")
AMOUNTS = ("taxable", *HEADS)
SETTLING = "gst_return"
NUMBER_LENGTH = 16  # the longest number a tax invoice may have (rule 46)
# An invoice to another state above this, to someone without a GSTIN, is listed on its own.
LARGE = Decimal(100_000)


# --- settings and rates ---------------------------
def is_on(books: Books, day: date) -> bool:
    return bool(books.gst_from) and day >= books.gst_from


def check_settings(books: Books, before: date | None) -> None:
    """Called while the settings are saved, with the day that was there before."""
    if books.gst_from == before:
        return
    if TaxLine.objects.exists():
        raise BusinessError("GST is counted already, so its first day cannot change.")
    if books.gst_from is None:
        return
    if books.gst_from < books.starts_on:
        raise BusinessError("GST cannot begin before the books do.")
    if not books.academy.gstin or not books.academy.state:
        raise BusinessError("Fill in the academy's GSTIN and state first, in Academy settings.")


def save_code(code: TaxCode, *, actor: Membership) -> TaxCode:
    if (code.kind == K.TAXABLE) != (code.rate > 0):
        raise BusinessError("Only a taxable rate has a percentage, and it needs one.")
    if code.rate > 100:
        raise BusinessError("The rate cannot be more than 100%.")
    if code.first and code.last and code.last < code.first:
        raise BusinessError("Its last day is before its first.")
    if TaxCode.objects.exclude(pk=code.pk).filter(name__iexact=code.name).exists():
        raise BusinessError("There is a rate with this name already.")
    old = TaxCode.objects.filter(pk=code.pk).first()
    if old and (old.kind, old.rate) != (code.kind, code.rate):
        if BillLine.objects.filter(tax=old).exists():
            raise BusinessError("This rate is used. End it with a last day, and add a new one.")
    return audit.save_and_record(
        code, "tax_code", ["name", "kind", "rate", "first", "last", "is_active"], actor=actor.user
    )


@transaction.atomic
def delete_code(code: TaxCode, *, actor: Membership) -> None:
    audit.record("tax_code.deleted", code, actor=actor.user, academy=code.academy)
    try:
        with transaction.atomic():
            code.delete()
    except RestrictedError:
        raise BusinessError("This rate is used. Turn it off instead.") from None


def check_code(code: TaxCode, day: date) -> None:
    if not code.is_active or (code.first and day < code.first) or (code.last and day > code.last):
        raise BusinessError(f"{code} is not in use on {day:%-d %B %Y}.")


# --- one bill or invoice ---------------------------
def states_of(bill: Bill) -> tuple[str, str]:
    """(where the seller is, where it is supplied)."""
    own, party = bill.academy.state, bill.party
    theirs = party.gstin[:2] or party.state or own
    if bill.kind == Bill.Kind.BILL:
        return theirs, bill.place or own
    return own, bill.place or theirs


def _claims(bill: Bill, line: BillLine) -> bool:
    """CGST and SGST of another state can never be claimed here."""
    return line.claim and states_of(bill)[1] == bill.academy.state


def work_out(bill: Bill, lines: list[BillLine]) -> None:
    """Fill in the taxable value and the GST of each line, and the sums."""
    on = is_on(services.books_of(bill.academy), bill.day)
    seller, place = states_of(bill)
    same = seller == place
    for x in lines:
        if x.tax_id and not on:
            raise BusinessError("The academy is not registered for GST on this day.")
        found = calculate(
            x.amount, x.tax.rate if x.tax_id else ZERO, same_state=same,
            inclusive=bill.inclusive and not bill.reverse_charge,
        )  # fmt: skip
        for name in AMOUNTS:
            setattr(x, name, getattr(found, name))
    for name in AMOUNTS:
        setattr(bill, name, sum((getattr(x, name) for x in lines), ZERO))
    tax = ZERO if bill.reverse_charge else bill.cgst + bill.sgst + bill.igst
    bill.total = bill.taxable + tax + bill.round_off


def check(bill: Bill, lines: list[BillLine]) -> None:
    """What GST needs before it can be posted."""
    academy, party = bill.academy, bill.party
    taxed = [x for x in lines if x.tax_id and x.tax.kind == K.TAXABLE]
    for x in lines:
        if x.tax_id:
            check_code(x.tax, bill.day)
    if bill.kind == Bill.Kind.BILL:
        if bill.reverse_charge and not taxed:
            raise BusinessError("Reverse charge needs a line with a rate of GST.")
        if taxed and not bill.reverse_charge and not party.gstin:
            raise BusinessError(f"{party} charges GST, so add their GSTIN first.")
        return
    if bill.reverse_charge:
        raise BusinessError("Only a vendor's bill can be on reverse charge.")
    books = services.books_of(academy)
    if not is_on(books, bill.day):
        return
    if not academy.gstin or not academy.state:
        raise BusinessError("Fill in the academy's GSTIN and state first, in Academy settings.")
    if states_of(bill)[1] == OUTSIDE_INDIA:
        raise BusinessError("Invoices to other countries are not covered here. Ask an accountant.")
    if any(not x.tax_id for x in lines):
        raise BusinessError("Choose the GST of each line. It can be nil or exempt.")
    if missing := next((x for x in taxed if not x.hsn), None):
        raise BusinessError(f"Type the HSN or SAC code of {missing.detail}.")
    if bill.day < first_open(books):
        raise BusinessError("The GST of this date is settled. Use a later date.")


def entry_lines(bill: Bill, lines: list[BillLine]) -> list[services.Line]:
    """What is posted. GST that cannot be claimed is part of the expense."""
    is_bill = bill.kind == Bill.Kind.BILL
    sign = 1 if is_bill else -1
    found: list[services.Line] = []
    heads: dict[str, Decimal] = defaultdict(Decimal)
    reverse = ZERO
    for x in lines:
        tax = x.cgst + x.sgst + x.igst
        own = x.taxable
        if is_bill and tax and not _claims(bill, x):
            own += tax
        else:
            for head in HEADS:
                heads[head] += getattr(x, head)
        if bill.reverse_charge:
            reverse += tax
        found.append((x.ledger, sign * own, x.detail))
    keys = INPUT if is_bill else OUTPUT
    found += [(keys[head], sign * amount, bill.number) for head, amount in heads.items()]
    found += [
        (A.GST_REVERSE, -reverse, bill.number),
        (A.ROUNDING, sign * bill.round_off, bill.number),
        (A.VENDORS if is_bill else A.CUSTOMERS, -sign * bill.total, bill.party.name),
    ]
    return found


def record(bill: Bill, lines: list[BillLine]) -> None:
    """What the returns count, one row for each rate and code of the document."""
    books = Books.objects.select_for_update().get(academy=bill.academy)
    if not is_on(books, bill.day):
        return
    is_bill = bill.kind == Bill.Kind.BILL
    seller, place = states_of(bill)
    month = bill.day.replace(day=1)
    if is_bill:  # one that comes late counts in the first month that is still open
        month = max(month, first_open(books))
    elif bill.day < first_open(books):  # settled while this was being issued
        raise BusinessError("The GST of this date is settled. Use a later date.")
    rows: dict[tuple, TaxLine] = {}
    for x in lines:
        if not x.tax_id:
            continue
        claimed = is_bill and _claims(bill, x)
        key = (x.tax.kind, x.tax.rate, x.hsn, claimed)
        row = rows.setdefault(key, TaxLine(
            academy=bill.academy, side=PURCHASE if is_bill else SALE, bill=bill, entry=bill.entry,
            month=month, day=bill.day, number=bill.number, name=bill.party.name,
            gstin=bill.party.gstin, place=place, is_inter=seller != place,
            is_import=seller == OUTSIDE_INDIA, is_reverse=bill.reverse_charge,
            is_claimed=claimed, kind=x.tax.kind, rate=x.tax.rate, hsn=x.hsn,
            document_total=bill.total, quantity=ZERO,
        ))  # fmt: skip
        row.quantity += x.quantity
        for name in AMOUNTS:
            setattr(row, name, getattr(row, name) + getattr(x, name))
    TaxLine.objects.bulk_create(rows.values())


def undo(**of) -> None:
    """Something posted is undone, so the returns forget it. Not once its month is settled."""
    rows = TaxLine.objects.filter(is_undone=False, **of)
    first = rows.first()
    if first is None:
        return
    books = Books.objects.select_for_update().get(academy=first.academy_id)
    if rows.filter(month__lt=first_open(books)).exists():
        raise BusinessError(
            "Its GST is settled already. Open that GST return again first, or ask your accountant "
            "for a credit note."
        )
    rows.update(is_undone=True)


@transaction.atomic
def hold(bill: Bill, *, actor: Membership, held: bool) -> None:
    """A vendor's bill that is not in GSTR-2B yet: its credit waits for a later month."""
    books = Books.objects.select_for_update().get(academy=bill.academy)
    rows = TaxLine.objects.filter(bill=bill, is_undone=False, side=PURCHASE, is_claimed=True)
    first = rows.first()
    if first is None:
        raise BusinessError("There is no GST to claim on this bill.")
    if bill.reverse_charge:
        raise BusinessError("GST on reverse charge does not wait for the vendor.")
    if (first.month is None) == held:
        return
    if first.month and first.month < first_open(books):
        raise BusinessError("This credit is used in a settled return.")
    month = None if held else max(bill.day.replace(day=1), first_open(books))
    rows.update(month=month)
    audit.record(
        "bill.credit_held" if held else "bill.credit_released", bill, actor=actor.user,
        academy=bill.academy, after={"number": bill.number, "month": month},
    )  # fmt: skip


# --- student fees ---------------------------
def fee_lines(books: Books, day: date, amount: Decimal, code: TaxCode | None):
    """(taxable value and GST, or None when no GST applies on this day). Fees contain their GST.
    The place is taken as the academy's own state."""
    if not is_on(books, day):
        return None
    if code is None:
        raise BusinessError("Choose the GST of these fees. It can be nil or exempt.")
    check_code(code, day)
    return calculate(amount, code.rate, inclusive=True, same_state=True)


def fee_record(books: Books, payment, entry, day: date, code: TaxCode, found, name: str) -> TaxLine:
    academy = books.academy
    return TaxLine(
        academy=academy, side=SALE, fee=payment, entry=entry, month=day.replace(day=1), day=day,
        number=entry.code, name=name[:150], place=academy.state, kind=code.kind, rate=code.rate,
        hsn=books.sac, document_total=payment.amount, **{n: getattr(found, n) for n in AMOUNTS},
    )  # fmt: skip


# --- periods ---------------------------
def first_open(books: Books) -> date:
    """The first day that no settled return covers. Always the first of a month."""
    last = GstReturn.objects.aggregate(d=Max("last"))["d"]
    return last + timedelta(days=1) if last else books.gst_from.replace(day=1)


def period(books: Books, day: date) -> tuple[date, date]:
    """The month or the quarter of `day`, from the first month that is open in it."""
    months = books.gst_months
    first = day.replace(day=1, month=(day.month - 1) // months * months + 1)
    last = add_months(first, months) - timedelta(days=1)
    return max(first, first_open(books)), last


def due(last: date, months: int) -> dict:
    """When both returns are due. A quarterly GSTR-3B is on the 22nd or 24th, by state."""
    after = last + timedelta(days=1)
    sales, own = (11, 20) if months == 1 else (13, 22)
    return {"gstr1": after.replace(day=sales), "gstr3b": after.replace(day=own)}


def counted(first: date, last: date):
    return TaxLine.objects.filter(is_undone=False, month__range=(first, last))


def _sums(rows, **match) -> dict:
    return {
        name: {n: found[f"{name}_{n}"] for n in AMOUNTS}
        for found in [
            rows.order_by().aggregate(
                **{
                    f"{name}_{n}": Coalesce(Sum(n, filter=q), ZERO)
                    for name, q in match.items()
                    for n in AMOUNTS
                }
            )
        ]
        for name in match
    }


def brought(first: date) -> dict:
    """Credit left from before: of the last settled return, or else from the opening balances."""
    last = GstReturn.objects.filter(last__lt=first).order_by("-last").first()
    if last:
        return {h: Decimal(last.figures["left"][h]) for h in HEADS}
    held = services.openings()
    return {h: max(held.get(services.ledger_of(INPUT[h]).pk, ZERO), ZERO) for h in HEADS}


def figures(first: date, last: date) -> dict:
    """Everything GSTR-3B asks for, from what is posted."""
    rows = counted(first, last)
    buys, taxed = Q(side=PURCHASE), Q(kind=K.TAXABLE)
    found = _sums(
        rows,
        sales=Q(side=SALE) & taxed,
        exempt=Q(side=SALE, kind__in=(K.NIL, K.EXEMPT)),
        outside=Q(side=SALE, kind=K.OUTSIDE),
        reverse=buys & Q(is_reverse=True) & taxed,
        bought=buys & Q(is_reverse=False, is_claimed=True) & taxed,
        bought_reverse=buys & Q(is_reverse=True, is_claimed=True, is_import=False) & taxed,
        bought_import=buys & Q(is_reverse=True, is_claimed=True, is_import=True) & taxed,
        not_claimed=buys & Q(is_claimed=False) & taxed,
        bought_exempt=buys & ~taxed,
    )
    before = brought(first)
    parts = ("bought", "bought_reverse", "bought_import")
    credit = {h: before[h] + sum(found[p][h] for p in parts) for h in HEADS}
    owed = {h: found["sales"][h] for h in HEADS}
    used, cash = set_off(owed, credit)
    spent = {h: sum((v for (s, _), v in used.items() if s == h), ZERO) for h in HEADS}
    reverse = sum(found["reverse"][h] for h in HEADS)
    return {
        **found,
        "before": before,
        "credit": credit,
        "used": [{"from": s, "to": t, "amount": v} for (s, t), v in used.items()],
        "spent": spent,
        "cash": cash,
        "left": {h: credit[h] - spent[h] for h in HEADS},
        "reverse_cash": reverse,
        "to_pay": sum(cash.values()) + reverse,
    }


def others_by_state(first: date, last: date) -> list[dict]:
    """Table 3.2: sales to other states, to people without a GSTIN."""
    rows = counted(first, last).filter(side=SALE, kind=K.TAXABLE, is_inter=True, gstin="")
    return [
        {**r, "place_name": STATE_NAMES[r["place"]]}
        for r in rows.order_by("place").values("place").annotate(
            taxable=Sum("taxable"), igst=Sum("igst"))
    ]  # fmt: skip


GROUPS = {
    "b2b": ~Q(gstin="") & Q(kind=K.TAXABLE),
    "b2cl": Q(gstin="", kind=K.TAXABLE, is_inter=True, document_total__gt=LARGE),
    "b2cs": Q(gstin="", kind=K.TAXABLE) & ~Q(is_inter=True, document_total__gt=LARGE),
    "free": ~Q(kind=K.TAXABLE),
}


def small_sales(first: date, last: date) -> list[dict]:
    """Table 7: sales to people without a GSTIN, one row for each state and rate."""
    rows = counted(first, last).filter(GROUPS["b2cs"], side=SALE).order_by("place", "rate")
    return [
        {**r, "place_name": STATE_NAMES[r["place"]]}
        for r in rows.values("place", "rate").annotate(**{n: Sum(n) for n in AMOUNTS})
    ]


def by_hsn(first: date, last: date) -> list[dict]:
    """Table 12, apart for buyers with and without a GSTIN."""
    rows = counted(first, last).filter(side=SALE).exclude(kind=K.OUTSIDE)
    found = (
        rows.annotate(business=~Q(gstin=""))
        .order_by("-business", "hsn", "rate")
        .values("business", "hsn", "rate")
        .annotate(units=Sum("quantity"), **{n: Sum(F(n)) for n in AMOUNTS})
    )
    return list(found)


def documents(first: date, last: date) -> list[dict]:
    """Table 13: the numbers that were given, and how many of them were cancelled."""
    invoices = Bill.objects.filter(kind=Bill.Kind.INVOICE, day__range=(first, last)).exclude(
        number=""
    )
    fees = TaxLine.objects.filter(side=SALE, month__range=(first, last)).exclude(fee=None)
    found = []
    for name, rows, gone in (
        ("Invoices", invoices, Q(status="cancelled")), ("Fee receipts", fees, Q(is_undone=True)),
    ):  # fmt: skip
        sums = rows.order_by().aggregate(
            first=Min("number"), last=Max("number"), count=Count("pk"),
            cancelled=Count("pk", filter=gone),
        )  # fmt: skip
        if sums["count"]:
            found.append({"name": name, **sums})
    return found


# --- settling ---------------------------
def _text(value):
    if isinstance(value, dict):
        return {k: _text(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_text(v) for v in value]
    return str(value) if isinstance(value, Decimal) else value


@transaction.atomic
def settle(academy, first: date, *, actor: Membership) -> GstReturn:
    """Use the credit, and move what is left to "GST to pay". Periods are settled in order."""
    books = Books.objects.select_for_update().select_related("academy").get(academy=academy)
    if not books.gst_from:
        raise BusinessError("The academy is not registered for GST.")
    start, last = period(books, first_open(books))
    if first != start:
        raise BusinessError(f"Settle {start:%B %Y} next.")
    if last >= services.today(academy):
        raise BusinessError("This period is not over yet.")
    found = figures(first, last)
    done = GstReturn.objects.create(
        academy=academy, first=first, last=last, figures=_text(found), to_pay=found["to_pay"],
        by_user=actor.user,
    )  # fmt: skip
    lines: list[services.Line] = []
    for h in HEADS:
        lines += [(OUTPUT[h], found["sales"][h]), (INPUT[h], -found["spent"][h])]
    lines += [(A.GST_REVERSE, found["reverse_cash"]), (A.GST_PAYABLE, -found["to_pay"])]
    done.entry = services.post(
        academy, day=last, source=SETTLING, source_id=done.public_id, note=f"{done} settled",
        lines=lines, actor=actor.user,
    )  # fmt: skip
    done.save()
    audit.record(
        "gst.settled", done, actor=actor.user, academy=academy, after={"to_pay": done.to_pay}
    )
    return done


@transaction.atomic
def reopen(done: GstReturn, *, actor: Membership, note: str) -> None:
    """Undo the last one, such as when a bill of that month was forgotten."""
    Books.objects.select_for_update().get(academy=done.academy_id)
    if GstReturn.objects.filter(first__gt=done.first).exists():
        raise BusinessError("Open the return after it first.")
    if done.filed_on:
        raise BusinessError("This return is filed. What was forgotten goes in the next one.")
    services.reverse(SETTLING, done.public_id, day=done.last, actor=actor.user)
    audit.record(
        "gst.reopened", done, actor=actor.user, academy=done.academy, reason=note,
        before={"to_pay": done.to_pay},
    )  # fmt: skip
    done.delete()


@transaction.atomic
def mark_filed(done: GstReturn, *, actor: Membership, filed_on: date, reference: str) -> GstReturn:
    """Only a note of what was done on the government's site. Nothing is sent from here."""
    done = GstReturn.objects.select_for_update(of=["self"]).get(pk=done.pk)
    if not done.last < filed_on <= services.today(done.academy):
        raise BusinessError("The day must be after the period, and not later than today.")
    done.filed_on, done.reference = filed_on, reference
    done.save()
    audit.record(
        "gst.filed", done, actor=actor.user, academy=done.academy,
        after={"filed_on": filed_on, "reference": reference},
    )  # fmt: skip
    return done


def payable() -> dict:
    """What is settled and not paid to the government yet, and the ledger that holds it."""
    ledger = services.ledger_of(A.GST_PAYABLE)
    moved = JournalLine.objects.filter(ledger=ledger).aggregate(
        s=Coalesce(Sum(F("credit") - F("debit")), ZERO)
    )
    return {"id": str(ledger.public_id), "name": ledger.name, "left": moved["s"]}


def to_do(academy, now: date) -> dict | None:
    """For the dashboard: a period that is over and not settled, or settled and not filed."""
    books = services.books_of(academy)
    if not books.gst_from:
        return None
    first, last = period(books, first_open(books))
    if last < now:
        return {"first": first, "last": last, "what": "settle", "due": due(last, books.gst_months)}
    done = GstReturn.objects.filter(filed_on=None).order_by("first").first()
    if done is None:
        return None
    return {"first": done.first, "last": done.last, "what": "file",
            "due": due(done.last, books.gst_months)}  # fmt: skip


def overview(academy, day: date | None = None) -> dict:
    """The page of one period: a settled one as it was settled, others as they are now."""
    books = Books.objects.select_related("academy").get(academy=academy)
    if not books.gst_from:
        return {"is_on": False}
    now = services.today(academy)
    opened = first_open(books)
    day = day or min(opened, now)
    done = GstReturn.objects.filter(first__lte=day, last__gte=day).first()
    if done:
        first, last = done.first, done.last
    else:
        first, last = period(books, max(day, opened))
    found = done.figures if done else figures(first, last)
    return {
        "is_on": True, "first": first, "last": last, "return": done,
        "can_settle": not done and last < now and first == opened,
        "is_over": last < now,
        "due": due(last, books.gst_months),
        "figures": found, "others": others_by_state(first, last),
        "next_open": period(books, opened)[0],
    }  # fmt: skip
