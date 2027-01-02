"""Matching the bank's statement with the books.

Nothing here posts by itself. A row of the bank is matched with lines that are in the books, or a
person adds what is missing, through the same vouchers, invoices and payments as everywhere else.
Lock order: the bank's ledger first, then whatever the action itself locks.
"""

import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, F, Max, Min, Q, Sum
from django.db.models.functions import Coalesce

from common import audit
from common.exceptions import BusinessError
from ledger import bank_files, payouts, reports, services, trade, vouchers
from ledger.models import (
    BankCheck,
    BankLine,
    BankMatch,
    BankStatement,
    Bill,
    BookMatch,
    JournalLine,
    Ledger,
    Payout,
    Receipt,
    Voucher,
)
from rbac.models import Membership

ZERO, DAY = Decimal(0), timedelta(days=1)
HOW = BankMatch.How
MOVED = F("debit") - F("credit")
AT_ONCE = 5000  # rows looked at in one go
LONG_AGO = 60 * DAY  # a cheque can be cashed this long after it is written
# A payment is in the books some days before the bank has it, and seldom after.
BEFORE, AFTER = 7 * DAY, 2 * DAY
SHORT = 6  # shorter references are found in texts by chance


def hold(ledger: Ledger) -> Ledger:
    """One person at a time for each account, so that nothing is matched twice."""
    found = (
        Ledger.objects.select_for_update(of=["self"]).select_related("academy").get(pk=ledger.pk)
    )
    if found.money != Ledger.Money.BANK:
        raise BusinessError("Choose a bank account.")
    return found


def checked_until(ledger: Ledger) -> date | None:
    return BankCheck.objects.filter(ledger=ledger).aggregate(d=Max("until"))["d"]


def unfound(ledger: Ledger):
    """Posted lines of this account that no row of the bank is matched with."""
    return JournalLine.objects.filter(ledger=ledger, found=None).annotate(moved=MOVED)


# --- importing ---------------------------
def look(ledger: Ledger, name: str, data: bytes, head=None, columns=None) -> dict:
    """Read a file without keeping it: what the columns seem to be, and what that gives."""
    rows = bank_files.table(name, data)
    if head is None or columns is None:
        head, columns = bank_files.guess(rows)
        before = BankStatement.objects.filter(ledger=ledger).first()
        if before:  # the same bank writes the same columns
            at = next((n for n, r in enumerate(rows[: bank_files.HEAD_WITHIN])
                       if r == before.head), None)  # fmt: skip
            if at is not None:
                head, columns = at, before.columns
    found = bank_files.read(rows, head, columns) if _enough(columns) else bank_files.Found()
    marks = [r.mark for r in found.rows]
    known = BankLine.objects.filter(ledger=ledger, mark__in=marks).count() if marks else 0
    return {"head": head, "columns": columns, "names": rows[head],
            "rows": rows[head + 1 : head + 7],
            "before": [" ".join(c for c in r if c)[:120] for r in rows[:head]][-5:],
            "found": found, "known": known}  # fmt: skip


def _enough(columns: dict) -> bool:
    return "day" in columns and ("amount" in columns or {"out", "in"} <= set(columns))


@transaction.atomic
def import_file(
    ledger: Ledger, name: str, data: bytes, *, actor: Membership, head: int, columns: dict
) -> tuple[BankStatement, int]:
    """Keep the rows that are not here yet, and match what can be matched."""
    ledger = hold(ledger)
    seen = look(ledger, name, data, head, columns)
    rows = seen["found"].rows
    if not _enough(columns):
        raise BusinessError("Say which columns have the date and the amounts.")
    if not rows:
        raise BusinessError("No movement was found with these columns.")
    if rows[-1].day > services.today(ledger.academy):
        raise BusinessError("There are days in it that have not come yet. Check the date column.")
    marks = {r.mark for r in rows}
    known = set(
        BankLine.objects.filter(ledger=ledger, mark__in=marks).values_list("mark", flat=True)
    )
    new = [r for r in rows if r.mark not in known]
    if not new:
        raise BusinessError("Everything in this file is here already.")
    until = checked_until(ledger)
    if until and new[0].day <= until:
        raise BusinessError(
            f"This account is checked until {until:%-d %B %Y}, and the file has new rows before "
            "that. Open that check again first."
        )
    statement = BankStatement.objects.create(
        academy=ledger.academy, ledger=ledger, file_name=name[:200], first=rows[0].day,
        last=rows[-1].day, added=len(new), known=len(known), head=seen["names"], columns=columns,
        by_user=actor.user,
    )  # fmt: skip
    BankLine.objects.bulk_create(
        BankLine(
            academy=ledger.academy, statement=statement, ledger=ledger, day=r.day, text=r.text,
            reference=r.reference, amount=r.amount, balance=r.balance, mark=r.mark,
        )
        for r in new
    )  # fmt: skip
    audit.record(
        "bank.imported", statement, actor=actor.user, academy=ledger.academy,
        after={"account": ledger, "rows": len(new), "from": rows[0].day, "to": rows[-1].day},
    )  # fmt: skip
    return statement, auto(ledger, actor=actor)


@transaction.atomic
def delete_statement(statement: BankStatement, *, actor: Membership) -> None:
    """One imported by mistake. Its matches are undone; the books are not touched."""
    ledger = hold(statement.ledger)
    until = checked_until(ledger)
    if until and statement.lines.filter(day__lte=until).exists():
        raise BusinessError("Some of its days are checked. Open that check again first.")
    if statement.lines.exclude(voucher=None).filter(match=None).exists():
        raise BusinessError("A voucher made from it waits for approval. Cancel the voucher first.")
    BankMatch.objects.filter(bank__statement=statement).delete()
    audit.record(
        "bank.statement_deleted", statement, actor=actor.user, academy=ledger.academy,
        before={"account": ledger, "rows": statement.added},
    )  # fmt: skip
    statement.delete()


# --- matching ---------------------------
def _join(ledger: Ledger, bank: list, books: list, how: str, by) -> BankMatch:
    match = BankMatch.objects.create(academy=ledger.academy, ledger=ledger, how=how, by_user=by)
    BookMatch.objects.bulk_create(
        BookMatch(academy=ledger.academy, match=match, line=x) for x in books
    )
    BankLine.objects.filter(pk__in=[x.pk for x in bank]).update(match=match)
    return match


def _letters(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", text.upper())


@transaction.atomic
def auto(ledger: Ledger, *, actor: Membership) -> int:
    """Match what leaves no doubt: the same amount with the same reference, or the only two of that
    amount within a few days. Returns how many rows of the bank were matched."""
    ledger = hold(ledger)
    rows = list(BankLine.objects.filter(ledger=ledger, match=None).order_by("day", "id")[:AT_ONCE])
    done = 0
    if rows:
        lines = list(
            unfound(ledger)
            .filter(
                entry__date__range=(rows[0].day - LONG_AGO, rows[-1].day + AFTER),
                moved__in={r.amount for r in rows},
            )
            .select_related("entry")
            .order_by("entry__date", "id")
        )
        by_amount = defaultdict(list)
        for x in lines:
            by_amount[x.moved].append(x)
        taken: set[int] = set()
        left = []
        for r in rows:
            words = _letters(f"{r.text} {r.reference}")
            same = [
                x for x in by_amount[r.amount]
                if x.pk not in taken and r.day - LONG_AGO <= x.entry.date <= r.day + AFTER
                and len(ref := _letters(x.entry.reference)) >= SHORT and ref in words
            ]  # fmt: skip
            if len(same) == 1:
                taken.add(same[0].pk)
                _join(ledger, [r], same, HOW.REFERENCE, actor.user)
                done += 1
            else:
                left.append(r)
        near = {
            r.pk: [x for x in by_amount[r.amount]
                   if x.pk not in taken and r.day - BEFORE <= x.entry.date <= r.day + AFTER]
            for r in left
        }  # fmt: skip
        wanted = defaultdict(int)
        for found in near.values():
            for x in found:
                wanted[x.pk] += 1
        for r in left:
            if len(near[r.pk]) == 1 and wanted[near[r.pk][0].pk] == 1:
                _join(ledger, [r], near[r.pk], HOW.AMOUNT, actor.user)
                done += 1
    _pair_undone(ledger, actor)
    return done


def _pair_undone(ledger: Ledger, actor: Membership) -> None:
    """Something posted and undone again, which the bank never saw, explains itself."""
    span = BankLine.objects.filter(ledger=ledger).aggregate(a=Min("day"), b=Max("day"))
    if span["b"] is None:
        return
    lines = list(
        unfound(ledger)
        .filter(entry__date__lte=span["b"])
        .exclude(entry__reverses=None)
        .select_related("entry")[:AT_ONCE]
    )
    firsts = {
        (x.entry_id, x.moved): x
        for x in unfound(ledger).filter(
            entry__in=[x.entry.reverses_id for x in lines], entry__date__lte=span["b"]
        )
    }
    waiting = set(BankLine.objects.filter(
        ledger=ledger, match=None, amount__in=[v for x in lines for v in (x.moved, -x.moved)]
    ).values_list("amount", flat=True))  # fmt: skip
    for x in lines:
        first = firsts.pop((x.entry.reverses_id, -x.moved), None)
        # A cheque that bounced is in the bank both times, so its rows are matched instead.
        if first and not {x.moved, -x.moved} & waiting:
            _join(ledger, [], [first, x], HOW.UNDONE, actor.user)


@transaction.atomic
def match(ledger: Ledger, bank_ids: list, book_ids: list, *, actor: Membership) -> BankMatch:
    """By hand. One payment in the bank can be several in the books, or the other way round."""
    ledger = hold(ledger)
    bank = list(BankLine.objects.filter(ledger=ledger, public_id__in=bank_ids, match=None))
    books = list(unfound(ledger).filter(public_id__in=book_ids))
    if len(bank) != len(set(bank_ids)) or len(books) != len(set(book_ids)):
        raise BusinessError("Some of these are matched already. Look again.")
    if len(bank) + len(books) < 2:
        raise BusinessError("Choose what belongs together.")
    gap = sum(x.amount for x in bank) - sum(x.moved for x in books)
    if gap:
        raise BusinessError(f"They differ by ₹{abs(gap):,.2f}. Both sides must be equal.")
    if any(x.voucher_id and x.voucher.status == Voucher.Status.WAITING for x in bank):
        raise BusinessError("A voucher made from this row waits for approval. Cancel it first.")
    found = _join(ledger, bank, books, HOW.HAND, actor.user)
    audit.record(
        "bank.matched", found, actor=actor.user, academy=ledger.academy,
        after={"account": ledger, "amount": sum(x.amount for x in bank), "rows": len(bank),
               "entries": len(books)},
    )  # fmt: skip
    return found


@transaction.atomic
def unmatch(found: BankMatch, *, actor: Membership) -> None:
    ledger = hold(found.ledger)
    until = checked_until(ledger)
    days = [*found.bank.values_list("day", flat=True)]
    days += found.books.values_list("line__entry__date", flat=True) if not days else []
    if until and min(days) <= until:
        raise BusinessError("This day is checked. Open that check again first.")
    audit.record(
        "bank.unmatched", found, actor=actor.user, academy=ledger.academy,
        before={"account": ledger, "how": found.get_how_display(),
                "amount": found.bank.aggregate(s=Sum("amount"))["s"]},
    )  # fmt: skip
    found.delete()


def suggest(row: BankLine) -> dict:
    """What a row could be: lines of the books of that amount, or something not recorded yet."""
    lines = (
        unfound(row.ledger)
        .filter(moved=row.amount, entry__date__range=(row.day - 180 * DAY, row.day + 30 * DAY))
        .select_related("entry")
    )
    found = {"lines": sorted(lines[:50], key=lambda x: abs(x.entry.date - row.day))[:10],
             "invoices": [], "payouts": []}  # fmt: skip
    if row.amount > 0:
        found["invoices"] = list(
            Bill.objects.filter(
                kind=Bill.Kind.INVOICE, status=Voucher.Status.POSTED, day__lte=row.day,
                paid=F("total") - row.amount,
            ).select_related("party")[:10]
        )  # fmt: skip
    else:
        found["payouts"] = list(
            Payout.objects.filter(status=Payout.Status.APPROVED, amount=-row.amount)[:10]
        )
    return found


# --- adding what is missing ---------------------------
def _open_row(row: BankLine) -> tuple[Ledger, BankLine]:
    ledger = hold(row.ledger)
    row = BankLine.objects.select_related("voucher").get(pk=row.pk)
    if row.match_id:
        raise BusinessError("This row is matched already.")
    if row.voucher_id and row.voucher.status not in (
        Voucher.Status.CANCELLED, Voucher.Status.REVERSED,
    ):  # fmt: skip
        raise BusinessError("A voucher was made from this row already.")
    return ledger, row


@transaction.atomic
def make_voucher(row: BankLine, against: Ledger, note: str, *, actor: Membership) -> Voucher:
    """Such as bank charges or interest. It goes the usual way, and is matched once it is posted."""
    ledger, row = _open_row(row)
    if against.pk == ledger.pk:
        raise BusinessError("Choose another ledger than the account itself.")
    size, comes_in = abs(row.amount), row.amount > 0
    kind = "contra" if against.money else "receipt" if comes_in else "payment"
    sides = ("debit", "credit") if comes_in else ("credit", "debit")
    made = vouchers.create(
        ledger.academy, actor=actor, type=kind, day=row.day, note=note, reference=row.reference,
        lines=[{"ledger": ledger, sides[0]: size}, {"ledger": against, sides[1]: size}],
    )  # fmt: skip
    BankLine.objects.filter(pk=row.pk).update(voucher=made)
    return vouchers.submit(made, actor=actor)


def voucher_posted(voucher: Voucher) -> None:
    """Called by `ledger.vouchers` when one is posted."""
    row = voucher.bank_lines.select_related("ledger").filter(match=None).first()
    if row is None:
        return
    line = unfound(row.ledger).filter(entry=voucher.entry, moved=row.amount).first()
    if line:
        _join(row.ledger, [row], [line], HOW.MADE, voucher.by_user)


@transaction.atomic
def receive(row: BankLine, invoice: Bill, *, actor: Membership) -> Receipt:
    """The row is a customer paying an invoice."""
    ledger, row = _open_row(row)
    if row.amount <= 0:
        raise BusinessError("This row is money that went out.")
    receipt = trade.receive(
        invoice, actor=actor, amount=row.amount, received_on=row.day, ledger=ledger,
        reference=(row.reference or row.text)[:120],
    )  # fmt: skip
    _join_entry(ledger, row, receipt.entry, actor)
    return receipt


@transaction.atomic
def pay(row: BankLine, payout: Payout, *, actor: Membership) -> Payout:
    """The row is a payment that Accounts had approved and nobody recorded yet."""
    ledger, row = _open_row(row)
    if payout.amount != -row.amount:
        raise BusinessError("This payment is of another amount.")
    last = unfound(ledger).aggregate(n=Max("pk"))["n"] or 0
    payout = payouts.pay(
        payout, actor=actor, paid_on=row.day, ledger=ledger, method="bank",
        reference=(row.reference or row.text)[:120],
    )  # fmt: skip
    line = unfound(ledger).filter(pk__gt=last, moved=row.amount).first()
    if line:
        _join(ledger, [row], [line], HOW.MADE, actor.user)
    return payout


def _join_entry(ledger: Ledger, row: BankLine, entry, actor: Membership) -> None:
    _join(ledger, [row], [unfound(ledger).get(entry=entry, moved=row.amount)], HOW.MADE, actor.user)


# --- do both agree? ---------------------------
def summary(ledger: Ledger, until: date | None = None, bank: Decimal | None = None) -> dict:
    """What the books say, what the bank says, and what explains the difference. Lines from before
    the first statement are taken as being in the bank."""
    rows = BankLine.objects.filter(ledger=ledger)
    span = rows.aggregate(first=Min("day"), last=Max("day"))
    checked = checked_until(ledger)
    if span["last"] is None:
        return {"first": None, "until": None, "checked_until": checked}
    until = until or span["last"]
    rows = rows.filter(day__lte=until)
    newest = rows.order_by("-day", "-id").first()
    if bank is None and newest:
        bank = newest.balance
    books = reports.balances(until, Q(ledger=ledger)).get(ledger.pk, ZERO)
    missing = rows.filter(match=None).aggregate(
        n=Count("pk"),
        into=Coalesce(Sum("amount", filter=Q(amount__gt=0)), ZERO),
        out=Coalesce(Sum("amount", filter=Q(amount__lt=0)), ZERO),
    )
    lines = unfound(ledger).filter(entry__date__lte=until)
    recent = lines.filter(entry__date__gte=span["first"]).aggregate(
        n=Count("pk"),
        into=Coalesce(Sum("debit"), ZERO),
        out=Coalesce(Sum("credit"), ZERO),
    )
    # Matched with a row of the bank that came after this day: not in the bank yet on it.
    later = JournalLine.objects.filter(
        ledger=ledger, entry__date__lte=until, found__match__bank__day__gt=until
    ).distinct().aggregate(
        into=Coalesce(Sum("debit"), ZERO), out=Coalesce(Sum("credit"), ZERO)
    )  # fmt: skip
    # And the other way round: in the bank by then, in the books only after.
    early = rows.filter(match__books__line__entry__date__gt=until).distinct().aggregate(
        s=Coalesce(Sum("amount"), ZERO)
    )["s"]  # fmt: skip
    not_in_bank = recent["into"] - recent["out"] + later["into"] - later["out"]
    expected = books - not_in_bank + missing["into"] + missing["out"] + early
    return {
        "first": span["first"], "until": until, "last": span["last"], "checked_until": checked,
        "books": books, "bank": bank,
        "not_in_bank_in": recent["into"] + later["into"],
        "not_in_bank_out": recent["out"] + later["out"],
        "not_in_bank": recent["n"],
        "not_in_books_in": missing["into"] + early, "not_in_books_out": -missing["out"],
        "not_in_books": missing["n"],
        "expected": expected, "difference": None if bank is None else bank - expected,
        "older": lines.filter(entry__date__lt=span["first"]).exclude(
            entry__type="opening").count(),
    }  # fmt: skip


@transaction.atomic
def finish(
    ledger: Ledger, *, actor: Membership, until: date, bank: Decimal | None = None
) -> BankCheck:
    """Both agree on this day. What is matched until then is fixed from now on."""
    ledger = hold(ledger)
    last = checked_until(ledger)
    if last and until <= last:
        raise BusinessError(f"This account is checked until {last:%-d %B %Y} already.")
    found = summary(ledger, until, bank)
    if found["until"] is None or not found["first"] <= until <= found["last"]:
        raise BusinessError("Choose a day that your statements cover.")
    if found["not_in_books"]:
        raise BusinessError(f"{found['not_in_books']} rows of the bank are not matched yet.")
    if found["bank"] is None:
        raise BusinessError("Type the balance that the bank shows on this day.")
    if found["difference"]:
        raise BusinessError(
            f"The books and the bank still differ by ₹{abs(found['difference']):,.2f}."
        )
    check = BankCheck.objects.create(
        academy=ledger.academy, ledger=ledger, until=until, books=found["books"],
        bank=found["bank"], waiting=found["not_in_bank_in"] - found["not_in_bank_out"],
        by_user=actor.user,
    )  # fmt: skip
    audit.record(
        "bank.checked", check, actor=actor.user, academy=ledger.academy,
        after={"books": check.books, "bank": check.bank},
    )  # fmt: skip
    return check


@transaction.atomic
def open_check(check: BankCheck, *, actor: Membership, note: str) -> None:
    hold(check.ledger)
    if BankCheck.objects.filter(ledger=check.ledger_id, until__gt=check.until).exists():
        raise BusinessError("Open the check after it first.")
    audit.record(
        "bank.check_opened", check, actor=actor.user, academy=check.academy, reason=note,
        before={"books": check.books, "bank": check.bank},
    )  # fmt: skip
    check.delete()


def waiting() -> dict:
    """For the dashboard."""
    rows = BankLine.objects.filter(match=None).order_by()
    found = rows.aggregate(n=Count("pk"))
    first = rows.values_list("ledger__public_id", flat=True).first()
    return {"rows": found["n"], "ledger": str(first) if first else None}
