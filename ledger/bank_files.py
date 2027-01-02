"""Reading a bank's statement: a CSV, a text file, or an Excel .xlsx. No database access here.

Every bank writes its own columns, above them its own heading, and below them its own totals. So a
guess is made of which column is what, and the person who uploads it can change that.
"""

import csv
import hashlib
import io
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree

from common.exceptions import BusinessError

MAX_BYTES = 5 * 1024 * 1024
MAX_OPEN = 60 * 1024 * 1024  # a small zip can unpack into far more
MAX_ROWS = 5000
MAX_COLUMNS = 40
HEAD_WITHIN = 60  # the column names are somewhere in the first rows
PARTS = ("day", "text", "reference", "out", "in", "amount", "side", "balance")
CENT = Decimal("0.01")
# Tried in this order, each on the columns that are still free.
WORDS = {
    "side": r"^(dr ?/ ?cr|cr ?/ ?dr|type|d/c|c/d|cr dr|dr cr)\b|debit ?/ ?credit",
    "balance": r"balance",
    "day": r"^(txn|tran|transaction|trans|posting|post)?[ .]*date\b",
    "out": r"withdrawal|debit|^dr\b|paid out|money out",
    "in": r"deposit|credit|^cr\b|paid in|money in",
    "amount": r"amount|^amt",
    "reference": r"\bref|chq|cheque|utr|instrument",
    "text": r"narration|description|particular|remark|detail",
}
DATES = (
    "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y", "%d-%m-%y", "%d.%m.%y", "%d-%b-%Y", "%d %b %Y",
    "%d/%b/%Y", "%d-%b-%y", "%d %b %y", "%d %B %Y", "%d-%B-%Y", "%b %d, %Y", "%Y-%m-%d", "%Y/%m/%d",
)  # fmt: skip


@dataclass
class Row:
    day: date
    text: str
    reference: str
    amount: Decimal
    balance: Decimal | None
    mark: str = ""


@dataclass
class Found:
    rows: list[Row] = field(default_factory=list)
    skipped: int = 0  # rows under the column names that are not a movement
    wrong_at: int | None = None  # the first row whose balance does not follow from the one before


# --- opening the file ---------------------------
def table(name: str, data: bytes) -> list[list[str]]:
    if len(data) > MAX_BYTES:
        raise BusinessError("This file is too big. Choose a shorter time, up to 5 MB.")
    if data[:4] == b"PK\x03\x04":
        rows = _xlsx(data)
    elif data[:4] == b"\xd0\xcf\x11\xe0":
        raise BusinessError(
            "This is an old Excel file (.xls) or one with a password. Open it in Excel, save it "
            "as .xlsx or CSV without a password, and try again."
        )
    elif data[:4] == b"%PDF":
        raise BusinessError("A PDF cannot be read. Download the statement as Excel or CSV.")
    else:
        rows = _text(data)
    rows = [r[:MAX_COLUMNS] for r in rows if any(c.strip() for c in r)]
    if not rows:
        raise BusinessError("There is nothing in this file.")
    if len(rows) > MAX_ROWS + HEAD_WITHIN:
        raise BusinessError(f"There are more than {MAX_ROWS} rows. Choose a shorter time.")
    return rows


def _text(data: bytes) -> list[list[str]]:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = data.decode("utf-16", "replace")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1252", "replace")
    if "\x00" in text or re.search(r"<(html|table|!doctype)", text[:2000], re.I):
        raise BusinessError("This file cannot be read. Save it in Excel as .xlsx or CSV first.")
    # The sign that splits the most lines into several parts.
    lines = text.splitlines()[:200]
    sign = max(",\t;|", key=lambda s: sum(line.count(s) >= 2 for line in lines))
    try:
        return [list(r) for r in csv.reader(io.StringIO(text), delimiter=sign)]
    except csv.Error:
        raise BusinessError("This file cannot be read. Is it a CSV?") from None


def _tag(element) -> str:
    return element.tag.rpartition("}")[2]


def _xml(book: zipfile.ZipFile, name: str):
    data = book.read(name)
    # A real workbook has neither; they are how a small file is made to fill the memory.
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data or data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        raise BusinessError("This Excel file cannot be read. Save it again, or use CSV.")
    return ElementTree.fromstring(data)


def _column(ref: str) -> int:
    n = 0
    for c in ref:
        if not c.isalpha():
            break
        n = n * 26 + ord(c.upper()) - 64
    return n - 1


def _xlsx(data: bytes) -> list[list[str]]:
    """The first sheet, as text. Only what a statement needs: no formulas, no formats."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as book:
            if sum(i.file_size for i in book.infolist()) > MAX_OPEN:
                raise BusinessError("This file is too big. Choose a shorter time.")
            names = set(book.namelist())
            links = {
                x.get("Id"): x.get("Target", "") for x in _xml(book, "xl/_rels/workbook.xml.rels")
            }
            sheet = next(x for x in _xml(book, "xl/workbook.xml").iter() if _tag(x) == "sheet")
            link = next(v for k, v in sheet.attrib.items() if k.endswith("}id"))
            path = links[link].lstrip("/")
            shared = []
            if "xl/sharedStrings.xml" in names:
                shared = [
                    "".join(t.text or "" for t in x.iter() if _tag(t) == "t")
                    for x in _xml(book, "xl/sharedStrings.xml")
                ]
            root = _xml(book, path if path.startswith("xl/") else f"xl/{path}")
    except BusinessError:
        raise
    except Exception:  # a damaged file can fail in many ways, and all of them mean the same
        raise BusinessError("This Excel file cannot be read. Save it again, or use CSV.") from None
    rows = []
    for row in (x for x in root.iter() if _tag(x) == "row"):
        cells: dict[int, str] = {}
        for n, cell in enumerate(row):
            at = _column(cell.get("r", "")) if cell.get("r") else n
            if not 0 <= at < MAX_COLUMNS:
                continue
            kind = cell.get("t")
            if kind == "inlineStr":
                cells[at] = "".join(t.text or "" for t in cell.iter() if _tag(t) == "t")
                continue
            value = next((v.text or "" for v in cell if _tag(v) == "v"), "")
            if kind == "s":
                n_ = int(value) if value.isdigit() else -1
                value = shared[n_] if 0 <= n_ < len(shared) else ""
            cells[at] = value
        rows.append([cells.get(i, "") for i in range(max(cells, default=-1) + 1)])
        if len(rows) > MAX_ROWS * 2:
            break
    return rows


# --- what each column is ---------------------------
def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def guess(rows: list[list[str]]) -> tuple[int, dict[str, int]]:
    """(the row with the column names, which column is what)."""
    best: tuple[int, dict[str, int]] = (0, {})
    for n, row in enumerate(rows[:HEAD_WITHIN]):
        names = [_clean(c).lower() for c in row]
        found: dict[str, int] = {}
        for part, words in WORDS.items():
            for at, name in enumerate(names):
                if at not in found.values() and len(name) < 60 and re.search(words, name):
                    found[part] = at
                    break
        if "day" not in found and "value date" in names:
            found["day"] = names.index("value date")
        if "out" in found and "in" in found:
            found.pop("amount", None)
            found.pop("side", None)
        enough = "day" in found and ("amount" in found or ("out" in found and "in" in found))
        if enough and len(found) > len(best[1]):
            best = n, found
    return best


def read_day(text: str) -> date | None:
    text = _clean(text)
    if re.fullmatch(r"\d{5}(\.\d+)?", text):  # how Excel keeps a date
        return date(1899, 12, 30) + timedelta(days=int(float(text)))
    for part in dict.fromkeys((text, text.split(" ")[0], text.split("T")[0])):
        for shape in DATES:  # the day always comes before the month
            try:
                found = datetime.strptime(part, shape).date()
            except ValueError:
                continue
            return found if 2000 <= found.year <= 2100 else None
    return None


def read_amount(text: str) -> Decimal | None:
    """Money out is negative when the text says so: -5, (5), 5 Dr."""
    text = _clean(text).upper().replace(",", "").replace("₹", "")
    text = re.sub(r"^(INR|RS\.?)\s*", "", text)
    found = re.fullmatch(r"(\()?\s*([+-])?\s*([\d.]+(?:E[+-]?\d{1,2})?)\s*\)?\s*(CR|DR)?\.?", text)
    if not found:
        return None
    opened, sign, number, side = found.groups()
    try:
        amount = Decimal(number).quantize(CENT)
    except InvalidOperation:
        return None
    if amount >= Decimal(10) ** 12:
        return None
    return -amount if opened or sign == "-" or side == "DR" else amount


def read(rows: list[list[str]], head: int, columns: dict[str, int]) -> Found:
    """The movements under the column names, oldest first."""
    found = Found()

    def cell(row, part) -> str:
        at = columns.get(part)
        return _clean(row[at]) if at is not None and at < len(row) else ""

    for row in rows[head + 1 :]:
        day, amount = read_day(cell(row, "day")), None
        if "amount" in columns:
            amount = read_amount(cell(row, "amount"))
            side = cell(row, "side").upper()
            if amount is not None and side[:1] in ("D", "W"):
                amount = -abs(amount)
            elif amount is not None and side[:1] == "C":
                amount = abs(amount)
        else:
            out, into = read_amount(cell(row, "out")), read_amount(cell(row, "in"))
            if out or into:
                amount = abs(into or Decimal(0)) - abs(out or Decimal(0))
        if day is None or not amount:
            found.skipped += 1
            continue
        found.rows.append(Row(
            day=day, text=cell(row, "text")[:300], reference=cell(row, "reference")[:60],
            amount=amount, balance=read_amount(cell(row, "balance")),
        ))  # fmt: skip
    if len(found.rows) > MAX_ROWS:
        raise BusinessError(f"There are more than {MAX_ROWS} rows. Choose a shorter time.")
    _in_order(found)
    _mark(found.rows)
    return found


def _breaks(rows: list[Row]) -> list[int]:
    return [
        n
        for n, (a, b) in enumerate(zip(rows, rows[1:], strict=False), start=1)
        if a.balance is not None and b.balance is not None and a.balance + b.amount != b.balance
    ]


def _in_order(found: Found) -> None:
    """Some banks write the newest first. The balances tell which way a single day goes."""
    rows = found.rows
    if len(rows) > 1:
        back = rows[::-1]
        newest_first = rows[0].day > rows[-1].day
        if newest_first or (
            rows[0].day == rows[-1].day and len(_breaks(back)) < len(_breaks(rows))
        ):
            rows = back
        rows = sorted(rows, key=lambda r: r.day)  # keeps the order within a day
    breaks = _breaks(rows)
    found.rows, found.wrong_at = rows, breaks[0] if breaks else None


def _mark(rows: list[Row]) -> None:
    """The same row in two files gets the same mark. Rows that are alike in one file are counted,
    so that two equal payments on one day both stay."""
    seen: Counter = Counter()
    for r in rows:
        key = "|".join(
            (str(r.day), str(r.amount), r.text.lower(), r.reference.lower(), str(r.balance or ""))
        )
        seen[key] += 1
        r.mark = hashlib.sha256(f"{key}|{seen[key]}".encode()).hexdigest()
