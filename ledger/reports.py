"""Reading the books. Every number here is a sum of posted lines, worked out by the database."""

from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Count, F, Q, Sum, Window
from django.db.models.functions import Coalesce, TruncMonth

from common.dates import add_months
from hr import approvals
from ledger.models import (
    RESULT,
    AccountCode,
    Bill,
    EntryType,
    JournalEntry,
    JournalLine,
    Kind,
    Ledger,
    Payout,
    Voucher,
)
from ledger.services import ZERO, books_of, today, year_dates, year_of

LEFT = Coalesce(Sum(F("debit") - F("credit")), ZERO)
NOT_CLOSING = ~Q(entry__type=EntryType.CLOSING)


def entries():
    return (
        JournalEntry.objects.select_related(
            "by_user", "reverses", "reversed_by", "voucher", "bill", "receipt__invoice"
        )
        .prefetch_related("lines__ledger")
        .annotate(total=Sum("lines__debit"))
        .order_by("-date", "-id")  # the model's own order is not used when something is summed
    )


def ledgers():
    return Ledger.objects.select_related("group__parent")


def balances(until: date | None = None, match: Q | None = None) -> dict[int, Decimal]:
    """Ledger ID: debit less credit, of everything posted up to and on `until`."""
    rows = JournalLine.objects.filter(match or Q())
    if until:
        rows = rows.filter(entry__date__lte=until)
    return dict(rows.order_by().values_list("ledger").annotate(left=LEFT))


def _row(ledger: Ledger, **numbers) -> dict:
    return {
        "id": str(ledger.public_id), "code": ledger.code, "name": ledger.name,
        "group": ledger.group.name, "kind": ledger.group.kind, **numbers,
    }  # fmt: skip


def _in_order():
    """An academy's chart is a few hundred ledgers at most, so a statement is not paged."""
    order = {k: n for n, k in enumerate(Kind.values)}
    return sorted(ledgers(), key=lambda x: (order[x.group.kind], x.group.order, x.code))


# --- statements ---------------------------
def trial_balance(academy, first: date, last: date) -> dict:
    """Opening, what moved, and closing of each ledger. Income and expenses begin with the year:
    what earlier years made, if they are not closed yet, is one line of its own."""
    year_first, _ = year_dates(books_of(academy), first)
    before = balances(first - timedelta(days=1), Q(entry__date__lt=first))
    earlier = balances(
        year_first - timedelta(days=1), Q(ledger__group__kind__in=RESULT)
    )  # fmt: skip
    moved = {
        pk: (debit, credit)
        for pk, debit, credit in JournalLine.objects.filter(
            NOT_CLOSING, entry__date__range=(first, last)
        )
        .order_by()
        .values_list("ledger")
        .annotate(d=Sum("debit"), c=Sum("credit"))
    }
    rows = []
    for ledger in _in_order():
        opening = before.get(ledger.pk, ZERO)
        if ledger.group.kind in RESULT:
            opening -= earlier.get(ledger.pk, ZERO)
        debit, credit = moved.get(ledger.pk, (ZERO, ZERO))
        if opening or debit or credit:
            rows.append(
                _row(
                    ledger, opening=opening, debit=debit, credit=credit,
                    closing=opening + debit - credit,
                )
            )  # fmt: skip
    if left := sum(earlier.values()):
        rows.append({
            "id": None, "code": "", "name": "Result of earlier years, not closed yet", "group": "",
            "kind": Kind.EQUITY, "opening": left, "debit": ZERO, "credit": ZERO, "closing": left,
        })  # fmt: skip
    return {"rows": rows, "totals": _sides(rows)}


def _sides(rows: list[dict]) -> dict:
    """The debit and the credit column of each part. Each pair is equal when the books are right."""
    found = {
        "debit": sum((r["debit"] for r in rows), ZERO),
        "credit": sum((r["credit"] for r in rows), ZERO),
    }
    for name in ("opening", "closing"):
        found[f"{name}_debit"] = sum((r[name] for r in rows if r[name] > 0), ZERO)
        found[f"{name}_credit"] = -sum((r[name] for r in rows if r[name] < 0), ZERO)
    return found


def profit_and_loss(first: date, last: date) -> dict:
    found = balances(last, NOT_CLOSING & Q(entry__date__gte=first, ledger__group__kind__in=RESULT))
    rows = []
    for ledger in _in_order():
        if amount := found.get(ledger.pk):
            sign = -1 if ledger.group.kind == Kind.INCOME else 1
            rows.append(_row(ledger, amount=amount * sign))
    income = sum((r["amount"] for r in rows if r["kind"] == Kind.INCOME), ZERO)
    expense = sum((r["amount"] for r in rows if r["kind"] == Kind.EXPENSE), ZERO)
    return {"rows": rows, "income": income, "expense": expense, "surplus": income - expense}


def balance_sheet(on: date) -> dict:
    found = balances(on)
    rows, result = [], ZERO
    for ledger in _in_order():
        amount = found.get(ledger.pk, ZERO)
        if ledger.group.kind in RESULT:
            result -= amount
        elif amount:
            sign = 1 if ledger.group.kind == Kind.ASSET else -1
            rows.append(_row(ledger, amount=amount * sign))
    sums = {k: sum((r["amount"] for r in rows if r["kind"] == k), ZERO) for k in Kind.values[:3]}
    return {
        "rows": rows, "assets": sums[Kind.ASSET], "liabilities": sums[Kind.LIABILITY],
        "equity": sums[Kind.EQUITY], "result": result,
        "difference": sums[Kind.ASSET] - sums[Kind.LIABILITY] - sums[Kind.EQUITY] - result,
    }  # fmt: skip


def statement(ledger: Ledger, first: date, last: date):
    """(balance before, lines with the balance after each, sums). Oldest first."""
    lines = JournalLine.objects.filter(ledger=ledger)
    before = lines.filter(entry__date__lt=first).aggregate(left=LEFT)["left"]
    within = lines.filter(entry__date__range=(first, last))
    sums = within.aggregate(
        debit=Coalesce(Sum("debit"), ZERO), credit=Coalesce(Sum("credit"), ZERO)
    )
    order = [F("entry__date").asc(), F("entry_id").asc(), F("id").asc()]
    rows = (
        within.select_related("entry")
        .annotate(moved=Window(Sum(F("debit") - F("credit")), order_by=order))
        .order_by(*order)
    )
    return before, rows, sums


# --- lists ---------------------------
def voucher_states() -> dict[str, Q]:
    s = Voucher.Status
    return {
        "draft": Q(status__in=[s.DRAFT, s.RETURNED]),
        "waiting": Q(status=s.WAITING),
        "posted": Q(status=s.POSTED),
        "undone": Q(status__in=[s.REVERSED, s.CANCELLED]),
    }


def late_bills(now: date) -> dict:
    """How many bills and invoices are past their day and not fully paid."""
    late = Q(status=Bill.Status.POSTED, paid__lt=F("total"), due_on__lt=now)
    return Bill.objects.order_by().aggregate(
        bills=Count("pk", filter=late & Q(kind=Bill.Kind.BILL)),
        invoices=Count("pk", filter=late & Q(kind=Bill.Kind.INVOICE)),
    )


def payout_states() -> dict[str, Q]:
    s = Payout.Status
    return {
        "waiting": Q(status=s.WAITING),
        "approved": Q(status=s.APPROVED),
        "paid": Q(status=s.PAID),
        "declined": Q(status=s.DECLINED),
    }


def dashboard(academy, member, can) -> dict:
    from ledger import bank, gst  # both read the reports too

    now = today(academy)
    data: dict = {"to_approve": approvals.waiting_for(member).count()}
    if can("payout.view"):
        states = payout_states()
        data["payouts"] = Payout.objects.order_by().aggregate(
            waiting=Count("pk", filter=states["waiting"]),
            to_pay=Count("pk", filter=states["approved"]),
            to_pay_sum=Coalesce(Sum("amount", filter=states["approved"]), ZERO),
        )
    if not can("books.view"):
        return data
    data["vouchers"] = Voucher.objects.order_by().aggregate(
        draft=Count("pk", filter=voucher_states()["draft"]),
        waiting=Count("pk", filter=voucher_states()["waiting"]),
    )
    held = balances(now)
    by_key = {x.key: x for x in Ledger.objects.exclude(key="")}
    money = {"cash": ZERO, "bank": ZERO}
    for pk, kind in Ledger.objects.exclude(money="").values_list("pk", "money"):
        money[kind] += held.get(pk, ZERO)
    A = AccountCode
    taxes = (
        A.PF_PAYABLE, A.EMPLOYER_PF_PAYABLE, A.ESI_PAYABLE, A.EMPLOYER_ESI_PAYABLE, A.TDS_PAYABLE,
        A.PT_PAYABLE, A.GST_PAYABLE, A.GST_REVERSE,
    )  # fmt: skip
    owed = lambda *keys: -sum((held.get(by_key[k].pk, ZERO) for k in keys), ZERO)  # noqa: E731
    year = year_of(academy, now)
    data |= {
        "bank_rows": bank.waiting(),
        "gst": gst.to_do(academy, now),
        **money,
        "salaries_to_pay": owed(A.SALARIES_PAYABLE),
        "claims_to_pay": owed(A.CLAIMS_PAYABLE),
        "vendors_to_pay": owed(A.VENDORS),
        "customers_to_pay": -owed(A.CUSTOMERS),
        "late": late_bills(now),
        "taxes_to_pay": owed(*taxes),
        "opening_gap": held.get(by_key[A.OPENING].pk, ZERO),
        "year": {
            "label": year.label,
            **{k: v for k, v in profit_and_loss(year.first, now).items() if k != "rows"},
        },
        "months": _months(now),
        "latest": entries()[:6],
    }
    return data


def _months(now: date) -> list[dict]:
    """Income and expenses of the last twelve months."""
    first = add_months(now.replace(day=1), -11)
    found: dict = {}
    for month, kind, left in (
        JournalLine.objects.filter(
            NOT_CLOSING, entry__date__range=(first, now), ledger__group__kind__in=RESULT
        )
        .order_by()
        .annotate(month=TruncMonth("entry__date"))
        .values_list("month", "ledger__group__kind")
        .annotate(left=LEFT)
    ):
        found[month, kind] = left
    return [
        {
            "month": m,
            "income": -found.get((m, Kind.INCOME), ZERO),
            "expense": found.get((m, Kind.EXPENSE), ZERO),
        }
        for m in (add_months(first, n) for n in range(12))
    ]
