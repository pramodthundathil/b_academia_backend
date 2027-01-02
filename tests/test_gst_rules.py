"""The arithmetic of GST and the reading of bank files. No database."""

import io
import zipfile
from datetime import date
from decimal import Decimal as D

import pytest

from common.exceptions import BusinessError
from common.gst import set_off
from ledger import bank_files as f


def heads(c, s, i):
    return {"cgst": D(c), "sgst": D(s), "igst": D(i)}


@pytest.mark.parametrize(
    ("owed", "credit", "cash"),
    [
        (heads(100, 100, 0), heads(30, 30, 0), heads(70, 70, 0)),
        # CGST credit never pays SGST.
        (heads(100, 100, 0), heads(250, 0, 0), heads(0, 100, 0)),
        # IGST credit goes where the own credit falls short.
        (heads(100, 100, 0), heads(100, 0, 100), heads(0, 0, 0)),
        (heads(100, 100, 50), heads(0, 0, 150), heads(0, 100, 0)),
        # What is left of CGST and SGST credit pays IGST.
        (heads(10, 10, 100), heads(60, 40, 0), heads(0, 0, 20)),
        (heads(0, 0, 0), heads(5, 5, 5), heads(0, 0, 0)),
    ],
)
def test_set_off(owed, credit, cash):
    used, left = set_off(owed, credit)
    assert left == cash
    assert sum(used.values()) == sum(owed.values()) - sum(cash.values())
    for h in credit:
        assert sum(v for (s, _), v in used.items() if s == h) <= credit[h]
    assert ("cgst", "sgst") not in used and ("sgst", "cgst") not in used


def test_igst_credit_is_used_up_before_the_others():
    used, left = set_off(heads(100, 100, 0), heads(100, 100, 50))
    assert used["igst", "cgst"] == 50 and used["cgst", "cgst"] == 50


def test_cgst_credit_pays_igst_before_sgst_credit():
    used, _ = set_off(heads(0, 0, 50), heads(40, 40, 0))
    assert (used["cgst", "igst"], used["sgst", "igst"]) == (40, 10)


HDFC = """HDFC BANK Ltd.,,,,,,
Account No :,123456,,,,,
Statement From : 01/12/2026,,,,,,
Date,Narration,Chq./Ref.No.,Value Dt,Withdrawal Amt.,Deposit Amt.,Closing Balance
********,**,**,**,**,**,**
01/12/26,UPI-SAM-9847,0000634,01/12/26,,"1,500.00","11,500.00"
02/12/26,NEFT DR-CITY BOOKS,N123456789,02/12/26,"1,000.00",,"10,500.00"
STATEMENT SUMMARY,,,,,,
Opening Balance,Dr Count,,,,,
"10,000.00",1,,,1000,1500,10500
"""
SBI = (
    "Txn Date\tValue Date\tDescription\tRef No./Cheque No.\tDebit\tCredit\tBalance\n"
    "5 Jan 2027\t5 Jan 2027\tBY CASH\t\t\t700.00\t1,700.00\n"
    "4 Jan 2027\t4 Jan 2027\tCHARGES\t\t 17.70\t \t1,000.00\n"
)
ICICI = (
    "S No.,Transaction Date,Transaction Remarks,Type,Amount (INR),Balance (INR)\n"
    "1,2027-01-04 10:22:11,Rent,DR,500,500 CR\n2,2027-01-05 09:00:00,Fee,CR,25.5,525.5 CR\n"
)


@pytest.mark.parametrize(
    ("text", "amounts", "first", "closing"),
    [
        (HDFC, ["1500", "-1000"], date(2026, 12, 1), "10500"),
        (SBI, ["-17.70", "700"], date(2027, 1, 4), "1700"),
        (ICICI, ["-500", "25.5"], date(2027, 1, 4), "525.5"),
    ],
)
def test_statements_of_different_banks(text, amounts, first, closing):
    rows = f.table("x.csv", text.encode())
    found = f.read(rows, *f.guess(rows))
    assert [r.amount for r in found.rows] == [D(a) for a in amounts]
    assert (found.rows[0].day, found.rows[-1].balance) == (first, D(closing))
    assert found.wrong_at is None


def test_swapped_columns_show():
    rows = f.table("x.csv", HDFC.encode())
    head, columns = f.guess(rows)
    found = f.read(rows, head, {**columns, "out": columns["in"], "in": columns["out"]})
    assert found.wrong_at == 1


def test_equal_rows_are_both_kept_and_known_again():
    text = "Date,Details,Amount\n01/01/2027,Fee,500\n01/01/2027,Fee,500\n"
    marks = [[r.mark for r in f.read(t, *f.guess(t)).rows]
             for t in (f.table("x", text.encode()), f.table("x", text.encode()))]  # fmt: skip
    assert len(set(marks[0])) == 2 and marks[0] == marks[1]


def test_amounts():
    for text, value in {
        "1,23,456.50": "123456.50", "(50)": "-50", "50.00 Dr": "-50", "₹ 5": "5", "Rs. 7": "7",
        "-3": "-3", "1.5E3": "1500", "599.04999999999995": "599.05",
    }.items():  # fmt: skip
        assert f.read_amount(text) == D(value), text
    for text in ("", "-", "abc", "1.2.3", "NaN", "1e99", "12/01/2027"):
        assert f.read_amount(text) is None, text


def xlsx(sheet: str, strings: str = "", kind: str = "") -> bytes:
    out = io.BytesIO()
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/workbook.xml", f'<workbook {ns} xmlns:r="{rel}"><sheets>'
                   '<sheet name="A" sheetId="1" r:id="rId1"/></sheets></workbook>')  # fmt: skip
        z.writestr("xl/_rels/workbook.xml.rels", '<Relationships><Relationship Id="rId1" '
                   'Target="worksheets/sheet1.xml"/></Relationships>')  # fmt: skip
        z.writestr("xl/sharedStrings.xml", f"<sst {ns}>{strings}</sst>")
        z.writestr("xl/worksheets/sheet1.xml",
                   f"{kind}<worksheet {ns}><sheetData>{sheet}</sheetData></worksheet>")  # fmt: skip
    return out.getvalue()


def test_an_excel_file():
    strings = "".join(f"<si><t>{x}</t></si>" for x in ("Date", "Narration", "Debit", "Credit"))
    head = "".join(f'<c r="{c}1" t="s"><v>{n}</v></c>' for n, c in enumerate("ABCD"))
    sheet = (
        f'<row r="1">{head}</row><row r="2"><c r="A2"><v>46391</v></c>'
        '<c r="B2" t="inlineStr"><is><t>Fee</t></is></c><c r="D2"><v>1500.5</v></c></row>'
    )
    rows = f.table("x.xlsx", xlsx(sheet, strings))
    [row] = f.read(rows, *f.guess(rows)).rows
    assert (row.day, row.text, row.amount) == (date(2027, 1, 4), "Fee", D("1500.50"))


@pytest.mark.parametrize(
    "data",
    [
        b"%PDF-1.4", b"\xd0\xcf\x11\xe0xx", b"PK\x03\x04broken", b"", b"<html><table></table>",
        xlsx("", kind='<!DOCTYPE a [<!ENTITY b "c">]>'), b"x" * (f.MAX_BYTES + 1),
    ],
    ids=["pdf", "xls", "broken", "empty", "html", "entities", "big"],
)  # fmt: skip
def test_files_that_are_refused(data):
    with pytest.raises(BusinessError):
        f.table("x", data)
