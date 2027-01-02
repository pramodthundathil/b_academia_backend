"""The only place that writes posted entries. Everything else calls `post` and `reverse`."""

from datetime import date, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import RestrictedError, Sum
from django.utils import timezone

from common import audit
from common.dates import add_months
from common.exceptions import BusinessError
from ledger.models import (
    RESULT,
    AccountCode,
    Books,
    EntryType,
    Group,
    JournalEntry,
    JournalLine,
    Ledger,
    Voucher,
    Year,
)

T = EntryType
ZERO = Decimal(0)
# A ledger, or the code of one that every academy has. A positive amount is a debit.
Line = tuple[Ledger | str, Decimal] | tuple[Ledger | str, Decimal, str]
PREFIX = {
    T.PAYMENT: "PAY", T.RECEIPT: "REC", T.JOURNAL: "JV", T.CONTRA: "CON", T.OPENING: "OB",
    T.CLOSING: "YC",
}  # fmt: skip
OPENING_SOURCE, CLOSING_SOURCE = "opening", "year_close"


def today(academy) -> date:
    return timezone.localtime(timezone.now(), ZoneInfo(academy.timezone)).date()


def books_of(academy) -> Books:
    books = Books.objects.get(academy=academy)
    books.academy = academy  # so that it is not read again
    return books


def ledger_of(key: str) -> Ledger:
    return Ledger.objects.get(key=key)


# --- years ---------------------------
def year_dates(books: Books, day: date) -> tuple[date, date]:
    """The financial year that `day` is in."""
    first = date(day.year if day.month >= books.year_month else day.year - 1, books.year_month, 1)
    return first, add_months(first, 12) - timedelta(days=1)


def year_of(academy, day: date, books: Books | None = None) -> Year:
    """It is made the first time something falls in it."""
    first, last = year_dates(books or books_of(academy), day)
    return Year.objects.get_or_create(academy=academy, first=first, defaults={"last": last})[0]


def open_year(academy, day: date, *, is_closing: bool = False) -> tuple[Books, Year]:
    """Lock the year of `day` for writing, or say why nothing can be written there. Locked days
    still let the closing of their year through."""
    books = books_of(academy)
    if day < books.starts_on:
        raise BusinessError(f"The books begin on {books.starts_on:%-d %B %Y}, after this date.")
    year = Year.objects.select_for_update().get(pk=year_of(academy, day, books).pk)
    if year.closed_at:
        raise BusinessError(f"The financial year {year} is closed. Use a later date.")
    # Read again: it may have been locked while this waited for the year.
    books.refresh_from_db()
    if books.locked_until and day <= books.locked_until and not is_closing:
        raise BusinessError(
            f"The books are locked until {books.locked_until:%-d %B %Y}. Use a later date."
        )
    return books, year


# --- posting ---------------------------
def current(source: str, source_id) -> JournalEntry | None:
    """The entry for this event that has not been undone."""
    return JournalEntry.objects.filter(
        source=source, source_id=source_id, reverses=None, reversed_by=None
    ).first()


def _type_of(lines: list[tuple[Ledger, Decimal, str]]) -> str:
    """Money going out is a payment, coming in a receipt, and only moving about a contra."""
    moved = [amount for ledger, amount, _ in lines if ledger.money]
    if not moved:
        return T.JOURNAL
    if len(moved) == len(lines):
        return T.CONTRA
    return T.RECEIPT if sum(moved) > 0 else T.PAYMENT


def _write(academy, books: Books, year: Year, type: str, lines, **fields) -> JournalEntry:
    number = year.numbers.get(type, 0) + 1
    year.numbers[type] = number
    year.save(update_fields=["numbers", "updated_at"])
    prefix = books.prefixes.get(type) or PREFIX[type]
    entry = JournalEntry.objects.create(
        academy=academy, year=year, type=type, number=number,
        code=f"{prefix}/{year.label}/{number:04d}", **fields,
    )  # fmt: skip
    JournalLine.objects.bulk_create(
        JournalLine(
            academy=academy, entry=entry, ledger=ledger, debit=max(amount, ZERO),
            credit=max(-amount, ZERO), detail=detail[:160],
        )
        for ledger, amount, detail in lines
    )  # fmt: skip
    return entry


@transaction.atomic
def post(
    academy, *, day: date, source: str, source_id, note: str, lines: list[Line], actor,
    type: str = "", reference: str = "",
) -> JournalEntry | None:  # fmt: skip
    """Write one event. A positive amount is a debit, a negative one a credit. Writing the same
    event again changes nothing. The caller must hold a lock on what the event is about."""
    if found := current(source, source_id):
        return found
    lines = [(line[0], line[1], line[2] if len(line) > 2 else "") for line in lines if line[1]]
    if not lines:
        return None
    if total := sum(amount for _, amount, _ in lines):
        raise BusinessError(f"Debit and credit are not equal: they differ by {abs(total)}.")
    if any(amount != amount.quantize(Decimal("0.01")) for _, amount, _ in lines):
        raise BusinessError("Amounts can have two decimals at most.")
    books, year = open_year(academy, day, is_closing=type == T.CLOSING)
    keys = {which for which, _, _ in lines if isinstance(which, str)}
    known = {x.key: x for x in Ledger.objects.filter(key__in=keys)}
    lines = [(known[w] if isinstance(w, str) else w, amount, d) for w, amount, d in lines]
    if any(ledger.academy_id != academy.pk for ledger, _, _ in lines):
        raise BusinessError("A ledger belongs to another academy.")
    return _write(
        academy, books, year, type or _type_of(lines), lines, date=day, source=source,
        source_id=source_id, note=note[:300], reference=reference, by_user=actor,
    )  # fmt: skip


@transaction.atomic
def reverse(source: str, source_id, *, day: date, actor, type: str = T.JOURNAL):
    """Undo an event with an entry the other way round, never dated before the event."""
    entry = current(source, source_id)
    if entry is None:
        return None
    academy, day = entry.academy, max(day, entry.date)
    books, year = open_year(academy, day, is_closing=type == T.CLOSING)
    lines = [(x.ledger, x.credit - x.debit, x.detail) for x in entry.lines.select_related("ledger")]
    return _write(
        academy,
        books,
        year,
        type,
        lines,
        date=day,
        source=source,
        source_id=source_id,
        note=f"Undone: {entry.code}, {entry.note}"[:300],
        reverses=entry,
        by_user=actor,
    )


# --- opening balances ---------------------------
def openings() -> dict[int, Decimal]:
    """Ledger ID: its opening balance, where a debit is positive."""
    entry = JournalEntry.objects.filter(
        source=OPENING_SOURCE, reverses=None, reversed_by=None
    ).first()
    if entry is None:
        return {}
    return {x.ledger_id: x.debit - x.credit for x in entry.lines.all()}


@transaction.atomic
def set_openings(academy, amounts: dict[Ledger, Decimal], *, actor) -> None:
    """What each ledger held when the books began. What does not balance goes to a ledger of its
    own, where it can be seen until it is found."""
    books = Books.objects.select_for_update().get(academy=academy)
    amounts = {ledger: amount for ledger, amount in amounts.items() if amount}
    for ledger in amounts:
        if ledger.group.kind in RESULT:
            raise BusinessError(f"{ledger.name}: income and expenses begin each year at nothing.")
        if ledger.key == AccountCode.OPENING:
            raise BusinessError(f"{ledger.name} is worked out from the others.")
    before = openings()
    lines: list[Line] = list(amounts.items())
    if gap := sum(amounts.values()):
        lines.append((ledger_of(AccountCode.OPENING), -gap))
    if before == {ledger.pk: amount for ledger, amount in lines}:
        return
    at = {"day": books.starts_on, "actor": actor.user, "type": T.OPENING}
    reverse(OPENING_SOURCE, books.public_id, **at)
    post(
        academy, source=OPENING_SOURCE, source_id=books.public_id, note="Opening balances",
        lines=lines, **at,
    )  # fmt: skip
    names = dict(Ledger.objects.filter(pk__in=before).values_list("pk", "name"))
    audit.record(
        "books.openings_set", books, actor=actor.user, academy=academy,
        before={"balances": {names[pk]: str(amount) for pk, amount in before.items()}},
        after={"balances": {str(ledger): str(amount) for ledger, amount in lines}},
    )  # fmt: skip


# --- settings, locking and closing ---------------------------
@transaction.atomic
def change_settings(academy, *, actor, **data) -> Books:
    from hr.rules import who_can

    books = Books.objects.select_for_update().get(academy=academy)
    before, was = audit.snapshot(books, list(data)), books.gst_from
    starts_on = data.get("starts_on", books.starts_on)
    month = data.get("year_month", books.year_month)
    if (starts_on, month) != (books.starts_on, books.year_month):
        if JournalEntry.objects.exists():
            raise BusinessError("Something is posted already, so the first day cannot change.")
        Year.objects.all().delete()
    if data.get("two_people") and not books.two_people:
        for code, what in (("voucher.approve", "vouchers"), ("payout.approve", "payments")):
            if who_can(code).count() < 2:
                raise BusinessError(f"At least two people must be able to approve {what} first.")
    for name, value in data.items():
        setattr(books, name, value)
    if "gst_from" in data:
        from ledger import gst

        gst.check_settings(books, was)
    books.save()
    audit.record_update("books.settings_changed", books, before, actor=actor.user, academy=academy)
    return books


@transaction.atomic
def lock_until(academy, day: date | None, *, actor, reason: str = "") -> Books:
    """Nothing more is posted on or before `day`. Unlocking, or an earlier day, needs a reason."""
    books = Books.objects.select_for_update().get(academy=academy)
    if day and day > today(academy):
        raise BusinessError("Only days that are over can be locked.")
    if books.locked_until and (day is None or day < books.locked_until) and not reason:
        raise BusinessError("Say why these days are opened again.")
    before = audit.snapshot(books, ["locked_until"])
    books.locked_until = day
    books.save()
    audit.record(
        "books.locked", books, actor=actor.user, academy=academy, reason=reason, before=before,
        after=audit.snapshot(books, ["locked_until"]),
    )  # fmt: skip
    return books


@transaction.atomic
def close_year(year: Year, *, actor) -> Year:
    """Move the year's income and expenses to retained earnings, and let nothing more in."""
    year = Year.objects.select_for_update().select_related("academy").get(pk=year.pk)
    academy = year.academy
    if year.closed_at:
        raise BusinessError("This year is closed already.")
    if year.last >= today(academy):
        raise BusinessError("This year is not over yet.")
    if Year.objects.filter(first__lt=year.first, closed_at=None).exists():
        raise BusinessError("Close the year before it first.")
    if Voucher.objects.filter(
        status__in=["draft", "waiting", "returned"], day__range=(year.first, year.last)
    ).exists():
        raise BusinessError("Some vouchers of this year are not posted yet. Post or cancel them.")
    sums = (
        JournalLine.objects.filter(
            entry__date__range=(year.first, year.last), ledger__group__kind__in=RESULT
        )
        .order_by()
        .values("ledger")
        .annotate(left=Sum("debit") - Sum("credit"))
        .exclude(left=0)
    )
    ledgers = Ledger.objects.in_bulk([s["ledger"] for s in sums])
    lines: list[Line] = [(ledgers[s["ledger"]], -s["left"]) for s in sums]
    result = sum(amount for _, amount in lines)
    if result:
        lines.append((ledger_of(AccountCode.RETAINED), -result))
    post(
        academy, day=year.last, source=CLOSING_SOURCE, source_id=year.public_id,
        note=f"Closing of {year}", lines=lines, actor=actor.user, type=T.CLOSING,
    )  # fmt: skip
    Year.objects.filter(pk=year.pk).update(
        closed_at=timezone.now(), closed_by=actor.user, updated_at=timezone.now()
    )
    year.refresh_from_db()
    audit.record(
        "books.year_closed", year, actor=actor.user, academy=academy,
        after={"surplus": result},
    )  # fmt: skip
    return year


@transaction.atomic
def reopen_year(year: Year, *, actor, reason: str) -> Year:
    year = Year.objects.select_for_update().select_related("academy").get(pk=year.pk)
    if not year.closed_at:
        raise BusinessError("This year is open.")
    if Year.objects.filter(first__gt=year.first).exclude(closed_at=None).exists():
        raise BusinessError("Open the year after it first.")
    year.closed_at = year.closed_by = None
    year.save()
    reverse(
        CLOSING_SOURCE, year.public_id, day=year.last, actor=actor.user, type=T.CLOSING
    )  # fmt: skip
    audit.record("books.year_reopened", year, actor=actor.user, academy=year.academy, reason=reason)
    year.refresh_from_db()
    return year


# --- the chart ---------------------------
def _not_used(item, words: str) -> None:
    if JournalLine.objects.filter(ledger=item).exists():
        raise BusinessError(words)


@transaction.atomic
def save_ledger(ledger: Ledger, *, actor) -> Ledger:
    """New or changed. What is posted already keeps its meaning."""
    old = Ledger.objects.select_related("group").filter(pk=ledger.pk).first()
    if ledger.money and ledger.group.kind != "asset":
        raise BusinessError("Cash and bank ledgers belong to a group of assets.")
    if old and (old.group.kind, old.money) != (ledger.group.kind, ledger.money):
        if old.key:
            raise BusinessError("The product itself uses this ledger, so its kind is fixed.")
        _not_used(old, "Something is posted to this ledger, so its kind is fixed.")
    if old and old.is_active and not ledger.is_active:
        if old.key:
            raise BusinessError("The product itself uses this ledger, so it cannot be turned off.")
        lines = JournalLine.objects.filter(ledger=old)
        if lines.aggregate(left=Sum("debit") - Sum("credit"))["left"]:
            raise BusinessError("This ledger still has a balance. Bring it to nothing first.")
    return audit.save_and_record(
        ledger, "ledger", [
            "code", "name", "group", "money", "description", "is_active", "bank_name", "branch",
            "account_number", "ifsc",
        ],
        actor=actor.user,
    )  # fmt: skip


def next_code(after: Ledger) -> str:
    """The first free code after that of another ledger."""
    used = set(Ledger.objects.values_list("code", flat=True))
    code = int(after.code) if after.code.isdigit() else 1000
    while str(code) in used:
        code += 1
    return str(code)


@transaction.atomic
def delete_ledger(ledger: Ledger, *, actor) -> None:
    if ledger.key:
        raise BusinessError("The product itself uses this ledger, so it cannot be deleted.")
    _not_used(ledger, "Something is posted to this ledger. Turn it off instead.")
    audit.record("ledger.deleted", ledger, actor=actor.user, academy=ledger.academy)
    try:
        with transaction.atomic():
            ledger.delete()
    except RestrictedError:
        raise BusinessError("A voucher uses this ledger. Turn it off instead.") from None


@transaction.atomic
def save_group(group: Group, *, actor) -> Group:
    parent = group.parent
    if parent and (
        parent.pk == group.pk or parent.parent_id or (group.pk and group.children.exists())
    ):
        raise BusinessError("A group can be inside one other group, and no deeper.")
    if parent and parent.kind != group.kind:
        raise BusinessError("Both groups must be of the same kind.")
    old = Group.objects.filter(pk=group.pk).first()
    if old and old.kind != group.kind and (old.ledgers.exists() or old.children.exists()):
        raise BusinessError("This group is not empty, so its kind is fixed.")
    return audit.save_and_record(
        group, "ledger_group", ["name", "kind", "parent", "order"], actor=actor.user
    )


@transaction.atomic
def delete_group(group: Group, *, actor) -> None:
    audit.record("ledger_group.deleted", group, actor=actor.user, academy=group.academy)
    try:
        with transaction.atomic():
            group.delete()
    except RestrictedError:
        raise BusinessError("This group is not empty. Move its ledgers first.") from None
