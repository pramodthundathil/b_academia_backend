# ruff: noqa: F811 - fixtures shared with the tests of bills and of HR
"""Bank statements: importing, matching with the books, and checking that both agree."""

import json

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext

from ledger.models import JournalEntry
from tests.test_api_accounts import (  # noqa: F401
    _today,
    balance,
    decide,
    get,
    ledger,
    make_hr,
    media_files,
    ok,
    patch,
    post,
    posted,
    refused,
    waiting,
)
from tests.test_api_trade import A, invoice, posted_bill, staff, totals_match  # noqa: F401

HEAD = "Date,Narration,Ref No,Withdrawal,Deposit,Balance"
COLUMNS = {"day": 0, "text": 1, "reference": 2, "out": 3, "in": 4, "balance": 5}


def statement(*rows, name="jan.csv"):
    """Rows of (day of January 2027, text, reference, amount), with balances from nothing."""
    lines, left = [HEAD], 0
    for day, text, ref, amount in rows:
        left += amount
        out, into = (-amount, "") if amount < 0 else ("", amount)
        lines.append(f"{day:02}/01/2027,{text},{ref},{out},{into},{left}")
    return SimpleUploadedFile(name, "\n".join(lines).encode(), "text/csv")


def look(api, file, **extra):
    body = {"ledger": ledger(api, "Bank account"), "file": file, **extra}
    return api.post(f"/api/v1/{A}/bank-statements/look/", body, format="multipart")


def send(api, file, columns=COLUMNS, head=0):
    return look_to(api, {"ledger": ledger(api, "Bank account"), "file": file, "head": head,
                         "columns": json.dumps(columns)})  # fmt: skip


def look_to(api, body):
    return api.post(f"/api/v1/{A}/bank-statements/", body, format="multipart")


def rows(api, **params):
    return ok(get(api, f"{A}/bank-lines", page_size=100, **params))["results"]


def summary(api, **params):
    return ok(get(api, f"{A}/bank-summary", ledger=ledger(api, "Bank account"), **params))


def unfound(api, **params):
    at = {"ledger": ledger(api, "Bank account"), **params}
    return ok(get(api, f"{A}/book-lines", **at))["results"]


def rent(api, amount="1000", day="2027-01-05", **extra):
    return posted(api, amount=amount, day=day, **extra)


# --- importing ---------------------------
def test_looking_keeps_nothing(staff):
    seen = ok(look(staff, statement((4, "Opening", "", 5000), (5, "RENT", "UTR1", -1000))))
    assert (seen["head"], seen["columns"], seen["count"]) == (0, COLUMNS, 2)
    assert (seen["money_in"], seen["money_out"], seen["closing"]) == (
        "5000.00",
        "1000.00",
        "4000.00",
    )
    assert seen["wrong_on"] is None
    assert rows(staff) == []
    swapped = {**COLUMNS, "out": 4, "in": 3}
    wrong = ok(look(staff, statement((4, "A", "", 5000), (5, "B", "", -1000)),
                    head=0, columns=json.dumps(swapped)))  # fmt: skip
    assert wrong["wrong_on"] == "2027-01-05"


def test_importing_the_same_days_twice_adds_only_what_is_new(staff):
    first = [(4, "A", "", 5000), (5, "B", "", -1000), (5, "B", "", -1000)]
    done = ok(send(staff, statement(*first)), 201)
    assert (done["added"], done["known"]) == (3, 0)
    refused(send(staff, statement(*first)), "here already")
    more = ok(send(staff, statement(*first, (6, "C", "", -500))), 201)
    assert (more["added"], more["known"]) == (1, 3)
    assert len(rows(staff)) == 4


def test_what_a_file_is_refused_for(staff):
    refused(send(staff, statement((25, "Later", "", 5))), "not come yet")
    refused(send(staff, statement((4, "A", "", 5)), {"text": 1}), "date and the amounts")
    for columns in ({"day": 99}, {"what": 1}, {"day": "0"}, [1]):
        assert send(staff, statement((4, "A", "", 5)), columns).status_code == 400, columns
    pdf = SimpleUploadedFile("a.pdf", b"%PDF-1.4", "application/pdf")
    refused(look(staff, pdf), "PDF")
    cash = {"ledger": ledger(staff, "Cash in hand"), "file": statement((4, "A", "", 5)), "head": 0,
            "columns": json.dumps(COLUMNS)}  # fmt: skip
    refused(look_to(staff, cash), "bank account")


# --- matching ---------------------------
def test_what_leaves_no_doubt_is_matched_by_itself(staff):
    rent(staff, reference="UTR12345678")
    rent(staff, reference="UTR12345679")  # the same amount on the same day
    rent(staff, "250")
    rent(staff, "70")
    rent(staff, "70")
    entries = JournalEntry.objects.all_tenants().count()
    done = ok(send(staff, statement(
        (5, "NEFT UTR-12345679 OWNER", "", -1000), (6, "IMPS", "UTR12345678", -1000),
        (8, "POS", "", -250), (8, "X", "", -70),
    )), 201)  # fmt: skip
    assert done["matched"] == 3
    found = {r["text"]: r["match"] for r in rows(staff)}
    assert found["IMPS"]["how"] == "reference" and found["POS"]["how"] == "amount"
    assert found["X"] is None  # either of two could be meant
    assert len(unfound(staff)) == 2
    assert JournalEntry.objects.all_tenants().count() == entries  # nothing is posted


def test_a_row_far_from_its_entry_is_only_suggested(staff):
    rent(staff, day="2026-12-01")
    ok(send(staff, statement((15, "CHEQUE", "", -1000))), 201)
    [row] = rows(staff)
    assert row["match"] is None
    found = ok(get(staff, f"{A}/bank-lines/{row['id']}/suggest"))
    assert [x["amount"] for x in found["lines"]] == ["-1000.00"]


def test_matching_several_by_hand_and_undoing_it(staff):
    rent(staff, "600")
    rent(staff, "400")
    ok(send(staff, statement((5, "BULK", "", -1000), (6, "OTHER", "", -5))), 201)
    bulk = next(r for r in rows(staff) if r["text"] == "BULK")
    books = [x["id"] for x in unfound(staff)]
    at = {"ledger": ledger(staff, "Bank account"), "bank": [bulk["id"]]}
    refused(post(staff, f"{A}/bank-matches", {**at, "books": books[:1]}), "differ by")
    made = ok(post(staff, f"{A}/bank-matches", {**at, "books": books}), 201)
    refused(post(staff, f"{A}/bank-matches", {**at, "books": books}), "matched already")
    assert unfound(staff) == []
    gone = staff.delete(f"/api/v1/{A}/bank-matches/{made['id']}/")
    assert gone.status_code == 204
    assert len(unfound(staff)) == 2
    assert all(r["match"] is None for r in rows(staff))


def test_something_undone_in_the_books_explains_itself(staff):
    found = rent(staff, "333")
    ok(post(staff, f"{A}/vouchers/{found['id']}/reverse", {"note": "x"}))
    ok(send(staff, statement((4, "A", "", 10), (20, "B", "", -5))), 201)
    assert unfound(staff) == []


# --- adding what is missing ---------------------------
def test_bank_charges_become_a_voucher_and_match_when_posted(staff):
    ok(send(staff, statement((4, "IN", "", 500), (9, "CHARGES", "", -118))), 201)
    row = next(r for r in rows(staff) if r["text"] == "CHARGES")
    url = f"{A}/bank-lines/{row['id']}/voucher"
    body = {"ledger": ledger(staff, "Bank charges"), "note": "Charges of January"}
    made = ok(post(staff, url, body), 201)
    refused(post(staff, url, body), "already")
    [row] = [r for r in rows(staff, show="open") if r["text"] == "CHARGES"]
    assert row["voucher"]["status"] == "waiting"
    assert balance(staff, "Bank charges") == 0  # it waits for approval like every voucher
    voucher = ok(get(staff, f"{A}/vouchers/{made['voucher']}"))
    assert (voucher["day"], voucher["type"]) == ("2027-01-09", "payment")
    ok(decide(staff, voucher))
    row = next(r for r in rows(staff) if r["text"] == "CHARGES")
    assert row["match"]["how"] == "made"
    assert balance(staff, "Bank charges") == 118


def test_a_cancelled_voucher_can_be_made_again(staff):
    ok(send(staff, statement((9, "INTEREST", "", 50))), 201)
    [row] = rows(staff)
    url = f"{A}/bank-lines/{row['id']}/voucher"
    body = {"ledger": ledger(staff, "Other income"), "note": "Interest"}
    made = ok(post(staff, url, body), 201)
    ok(post(staff, f"{A}/vouchers/{made['voucher']}/cancel", {"note": "x"}))
    assert ok(post(staff, url, body), 201)["voucher"] != made["voucher"]


def test_a_customer_and_a_vendor_found_in_the_statement(staff):
    sold, bill = invoice(staff, "800"), posted_bill(staff, "300")
    ok(post(staff, f"{A}/bills/{bill['id']}/pay", {"amount": "300"}))
    ok(decide(staff, waiting(staff, "vendor")))
    ok(send(staff, statement((12, "GREEN SCHOOL", "UTR77", 800), (13, "CITY", "", -300))), 201)
    into, out = sorted(rows(staff), key=lambda r: r["day"])
    found = ok(get(staff, f"{A}/bank-lines/{into['id']}/suggest"))
    assert found["invoices"][0]["id"] == sold["id"]
    done = ok(post(staff, f"{A}/bank-lines/{into['id']}/receive", {"invoice": sold["id"]}))
    assert done["match"]["how"] == "made"
    assert ok(get(staff, f"{A}/invoices/{sold['id']}"))["left"] == "0.00"
    [payout] = ok(get(staff, f"{A}/bank-lines/{out['id']}/suggest"))["payouts"]
    ok(post(staff, f"{A}/bank-lines/{out['id']}/pay", {"payout": payout["id"]}))
    assert ok(get(staff, f"{A}/bills/{bill['id']}"))["left"] == "0.00"
    assert all(r["match"] for r in rows(staff))
    assert summary(staff)["difference"] == "0.00"
    totals_match()


# --- do both agree? ---------------------------
def test_the_difference_is_explained_and_the_month_is_checked(staff):
    rent(staff, "5000", "2027-01-04", type="receipt", debit="Bank account", credit="Other income")
    rent(staff, "1000", "2027-01-05")
    cheque = rent(staff, "70", "2027-01-08")  # not cashed yet
    ok(send(staff, statement((4, "IN", "", 5000), (5, "RENT", "", -1000), (9, "FEE", "", -20))),
       201)  # fmt: skip
    found = summary(staff)
    assert (found["books"], found["bank"], found["expected"]) == ("3930.00", "3980.00", "3980.00")
    assert (found["not_in_bank_out"], found["not_in_books_out"]) == ("70.00", "20.00")
    assert found["difference"] == "0.00"
    url = f"/api/v1/{A}/bank-checks/?ledger={ledger(staff, 'Bank account')}"

    def check(**body):
        return staff.post(url, body, format="json")

    refused(check(until="2027-01-09"), "1 rows")
    ok(check(until="2027-01-08"), 201)  # only until the day before the fee
    fee = next(r for r in rows(staff) if r["text"] == "FEE")
    made = ok(post(staff, f"{A}/bank-lines/{fee['id']}/voucher",
                   {"ledger": ledger(staff, "Bank charges"), "note": "Fee"}), 201)  # fmt: skip
    ok(decide(staff, ok(get(staff, f"{A}/vouchers/{made['voucher']}"))))
    done = ok(check(until="2027-01-09"), 201)
    assert (done["books"], done["bank"], done["waiting"]) == ("3910.00", "3980.00", "-70.00")
    # What was checked is fixed.
    old = next(r for r in rows(staff) if r["text"] == "RENT")
    refused(staff.delete(f"/api/v1/{A}/bank-matches/{old['match']['id']}/"), "checked")
    [file] = ok(get(staff, f"{A}/bank-statements"))["results"]
    refused(staff.delete(f"/api/v1/{A}/bank-statements/{file['id']}/"), "checked")
    refused(send(staff, statement((3, "EARLIER", "", 1))), "checked until")
    # The cheque is cashed later, and is matched although its own day is checked.
    later = [(4, "IN", "", 5000), (5, "RENT", "", -1000), (9, "FEE", "", -20), (11, "CHQ", "", -70)]
    assert ok(send(staff, statement(*later)), 201)["matched"] == 1
    assert cheque["number"] in next(
        r["match"]["entries"][0]["code"] for r in rows(staff) if r["text"] == "CHQ"
    )
    assert summary(staff, until="2027-01-09")["difference"] == "0.00"  # as it was on that day
    assert summary(staff)["difference"] == "0.00"
    checks = ok(get(staff, f"{A}/bank-checks"))["results"]
    refused(post(staff, f"{A}/bank-checks/{checks[1]['id']}/open", {"note": "x"}), "after it")
    opened = post(staff, f"{A}/bank-checks/{checks[0]['id']}/open", {"note": "x"})
    assert opened.status_code == 204


def test_a_wrong_opening_balance_shows(staff):
    rent(staff, "1000", "2027-01-05")
    file = f"{HEAD}\n05/01/2027,RENT,,1000,,9000\n"
    ok(send(staff, SimpleUploadedFile("a.csv", file.encode())), 201)
    assert summary(staff)["difference"] == "10000.00"
    assert summary(staff, bank="-1000")["difference"] == "0.00"


def test_deleting_a_statement_leaves_the_books_alone(staff):
    rent(staff, "1000", "2027-01-05")
    ok(send(staff, statement((5, "RENT", "", -1000))), 201)
    assert unfound(staff) == []
    [file] = ok(get(staff, f"{A}/bank-statements"))["results"]
    assert staff.delete(f"/api/v1/{A}/bank-statements/{file['id']}/").status_code == 204
    assert rows(staff) == [] and len(unfound(staff)) == 1
    assert balance(staff, "Rent") == 1000


# --- speed, and who ---------------------------
def test_lists_ask_the_database_a_fixed_number_of_times(staff):
    url = f"/api/v1/{A}/bank-lines/"

    def queries():
        with CaptureQueriesContext(connection) as seen:
            assert staff.get(url).status_code == 200
        return len(seen)

    def add(day):
        rent(staff, f"{day}00", f"2027-01-{day:02}")
        ok(send(staff, statement((day, f"R{day}", "", -day * 100))), 201)

    add(4)
    add(5)
    few = queries()
    for day in range(6, 11):
        add(day)
    assert all(r["match"] for r in rows(staff))
    assert queries() == few


def test_permissions_and_other_academies(staff, make_hr, academy, api_for, make_academy):
    rent(staff)
    ok(send(staff, statement((5, "RENT", "", -1000), (6, "X", "", -5))), 201)
    matched = next(r for r in rows(staff) if r["match"])
    left = next(r for r in rows(staff) if not r["match"])
    viewer = make_hr(academy, "books.view")
    assert len(rows(viewer)) == 2
    assert send(viewer, statement((7, "A", "", 1))).status_code == 403
    clerk = make_hr(academy, "bank.match")
    body = {"ledger": ledger(clerk, "Rent"), "note": "x"}
    assert post(clerk, f"{A}/bank-lines/{left['id']}/voucher", body).status_code == 403
    assert get(make_hr(academy, "voucher.create"), f"{A}/bank-lines").status_code == 403
    other = api_for(make_academy(2))
    assert rows(other) == []
    mine = ledger(staff, "Bank account")
    for url in ("bank-summary", "book-lines"):
        assert get(other, f"{A}/{url}", ledger=mine).status_code == 404, url
    assert get(other, f"{A}/bank-lines/{left['id']}/suggest").status_code == 404
    gone = other.delete(f"/api/v1/{A}/bank-matches/{matched['match']['id']}/")
    assert gone.status_code == 404
    theirs = {"ledger": ledger(other, "Bank account"), "bank": [left["id"]], "books": []}
    refused(post(other, f"{A}/bank-matches", theirs))
    wrong = {"ledger": mine, "file": statement((7, "A", "", 1)), "head": 0,
             "columns": json.dumps(COLUMNS)}  # fmt: skip
    assert look_to(other, wrong).status_code == 400


@pytest.mark.parametrize("bad", ["", "x"])
def test_a_bank_account_has_to_be_named(staff, bad):
    assert get(staff, f"{A}/bank-summary", ledger=bad).status_code == 400
