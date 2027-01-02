# ruff: noqa: F811 - fixtures shared with test_api_accounts
"""Vendors, bills and their payment, customers, invoices, money received, and student fees."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext

from enrollments.models import Enrollment, Payment
from ledger.models import JournalLine
from tests.test_api_accounts import (  # noqa: F401
    A,
    _today,
    balance,
    decide,
    delete,
    get,
    ledger,
    make_hr,
    media_files,
    ok,
    patch,
    post,
    refused,
)
from tests.test_api_enrollments import body_for
from tests.test_api_hr import pay, start


@pytest.fixture
def staff(api):
    """The Academy Admin, who may do everything."""
    return api


def vendor(api, name="City Books", **extra):
    return ok(post(api, f"{A}/vendors", {"name": name, **extra}), 201)


def customer(api, name="Green School", **extra):
    return ok(post(api, f"{A}/customers", {"name": name, **extra}), 201)


def lines(api, name, *amounts):
    at = ledger(api, name)
    return [{"ledger": at, "detail": f"Item {n}", "rate": x} for n, x in enumerate(amounts, 1)]


def bill_body(api, party, *amounts, number="B-1", on="Teaching materials", **extra):
    return {
        "party": party["id"], "number": number, "day": "2027-01-05", "due_on": "2027-01-15",
        "note": "Workbooks", "lines": lines(api, on, *(amounts or ["1000"])), **extra,
    }  # fmt: skip


def bill(api, *amounts, **extra):
    return ok(post(api, f"{A}/bills", bill_body(api, vendor(api), *amounts, **extra)), 201)


def posted_bill(api, *amounts):
    found = bill(api, *amounts)
    found = ok(post(api, f"{A}/bills/{found['id']}/submit"))
    ok(decide(api, found))
    return ok(get(api, f"{A}/bills/{found['id']}"))


def invoice(api, *amounts, issue=True, **extra):
    body = bill_body(api, customer(api), *amounts, number="", on="Study materials", **extra)
    found = ok(post(api, f"{A}/invoices", body), 201)
    return ok(post(api, f"{A}/invoices/{found['id']}/issue")) if issue else found


def receipt(api, amount="400", **extra):
    return {"amount": amount, "received_on": "2027-01-12", "ledger": ledger(api, "Bank account"),
            "reference": "UTR9", **extra}  # fmt: skip


def totals_match():
    rows = JournalLine.objects.all()
    assert sum(x.debit for x in rows) == sum(x.credit for x in rows)


# --- bills ---------------------------
def test_a_bill_is_approved_posted_and_paid_in_parts(api, staff):
    found = posted_bill(staff, "600", "400")
    assert (found["status"], found["total"], found["left"]) == ("posted", "1000.00", "1000.00")
    assert balance(staff, "Teaching materials") == 1000
    assert balance(staff, "Vendors to pay") == -1000
    url = f"{A}/bills/{found['id']}"
    refused(post(staff, f"{url}/pay", {"amount": "1000.01"}))
    asked = ok(post(staff, f"{url}/pay", {"amount": "250"}))
    assert asked["payout"]["status"] == "waiting" and asked["paid"] == "0.00"
    refused(post(staff, f"{url}/pay", {"amount": "250"}))  # one at a time
    refused(post(staff, f"{url}/cancel", {"note": "x"}))
    [payment] = ok(get(staff, f"{A}/payouts", kind="vendor"))["results"]
    pay = {"paid_on": "2027-01-10", "method": "bank", "ledger": ledger(staff, "Bank account")}
    refused(post(staff, f"{A}/payouts/{payment['id']}/pay", pay))  # not approved yet
    ok(decide(staff, payment))
    done = ok(post(staff, f"{A}/payouts/{payment['id']}/pay", pay))
    assert done["status"] == "paid" and len(done["entries"]) == 2
    assert {f["label"]: f["value"] for f in done["facts"]}["Paid until now"] == "250.00"
    found = ok(get(staff, url))
    assert (found["paid"], found["left"]) == ("250.00", "750.00")
    assert found["status_label"] == "Partly paid"
    assert balance(staff, "Vendors to pay") == -750
    assert balance(staff, "Bank account") == -250
    refused(post(staff, f"{url}/cancel", {"note": "x"}))  # something is paid
    # A paid payment cannot be used to pay the next one.
    ok(post(staff, f"{url}/pay", {"amount": "750"}))
    newest = ok(get(staff, f"{A}/payouts", kind="vendor", show="waiting"))["results"][0]
    ok(decide(staff, newest))
    refused(post(staff, f"{A}/payouts/{payment['id']}/pay", pay))
    ok(post(staff, f"{A}/payouts/{newest['id']}/pay", pay))
    assert ok(get(staff, url))["status_label"] == "Paid"
    totals_match()


def test_a_bill_sent_back_is_corrected(staff):
    found = bill(staff)
    url = f"{A}/bills/{found['id']}"
    found = ok(post(staff, f"{url}/submit"))
    refused(patch(staff, url, {"note": "No"}))
    refused(post(staff, f"{url}/pay", {"amount": "1"}))
    ok(decide(staff, found, "decline", "Wrong amount"))
    assert ok(get(staff, url))["status"] == "returned"
    changed = ok(patch(staff, url, {"lines": lines(staff, "Rent", "10.50")}))
    assert changed["total"] == "10.50"
    half = [{"ledger": ledger(staff, "Rent"), "detail": "No price"}]
    assert patch(staff, url, {"lines": half}).status_code == 400
    assert balance(staff, "Vendors to pay") == 0


def test_a_declined_vendor_payment_is_asked_again_or_taken_back(staff):
    found = posted_bill(staff)
    url = f"{A}/bills/{found['id']}"
    ok(post(staff, f"{url}/pay", {"amount": "1000"}))
    [payment] = ok(get(staff, f"{A}/payouts"))["results"]
    ok(decide(staff, payment, "decline", "Next month"))
    detail = ok(get(staff, f"{A}/payouts/{payment['id']}"))
    assert detail["can"] == {"ask_again": True, "take_back": False}
    assert post(staff, f"{A}/payouts/{payment['id']}/again").status_code == 204
    newest = ok(get(staff, f"{A}/payouts", show="waiting"))["results"][0]
    assert post(staff, f"{A}/payouts/{newest['id']}/take-back").status_code == 204
    cancelled = ok(post(staff, f"{url}/cancel", {"note": "Sent back the books"}))
    assert cancelled["status"] == "cancelled"
    assert balance(staff, "Vendors to pay") == 0
    totals_match()


def test_the_same_bill_is_not_entered_twice(staff):
    party = vendor(staff)
    once = str(uuid.uuid4())
    first = ok(post(staff, f"{A}/bills", bill_body(staff, party, once=once)), 201)
    again = ok(post(staff, f"{A}/bills", bill_body(staff, party, once=once)), 201)
    assert first["id"] == again["id"]
    refused(post(staff, f"{A}/bills", bill_body(staff, party)))  # the same number
    ok(post(staff, f"{A}/bills", bill_body(staff, party, number="B-2")), 201)
    ok(post(staff, f"{A}/bills/{first['id']}/cancel", {"note": "Wrong"}))
    ok(post(staff, f"{A}/bills", bill_body(staff, party)), 201)


def test_what_a_bill_refuses(staff):
    party, buyer = vendor(staff), customer(staff)
    url = f"{A}/bills"
    refused(post(staff, url, bill_body(staff, buyer)))  # a customer sends no bills
    refused(post(staff, url, bill_body(staff, party, due_on="2027-01-01")))
    assert post(staff, url, bill_body(staff, party, "0")).status_code == 400
    assert post(staff, url, bill_body(staff, party, "1.005")).status_code == 400
    for n, wrong in enumerate(({"number": ""}, {"day": "2027-02-01", "due_on": "2027-02-01"},
                               {"on": "Bank account"}, {"on": "Vendors to pay"})):  # fmt: skip
        made = ok(post(staff, url, bill_body(staff, party, **{"number": f"W{n}", **wrong})), 201)
        refused(post(staff, f"{url}/{made['id']}/submit"))
    refused(post(staff, f"{A}/vendors", {"name": "city books"}))  # there already
    refused(delete(staff, f"{A}/vendors/{party['id']}"))  # it has bills


def test_a_bill_keeps_its_scan(staff, media_files):
    found = bill(staff)
    scan = SimpleUploadedFile("bill.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")
    url = f"/api/v1/{A}/bills/{found['id']}/files/"
    [file] = ok(staff.post(url, {"file": scan}, format="multipart"), 201)["files"]
    assert staff.get(file["link"]).status_code == 200
    ok(post(staff, f"{A}/bills/{found['id']}/submit"))
    refused(delete(staff, f"{A}/bills/{found['id']}/files/{file['id']}"))


# --- invoices ---------------------------
def test_an_invoice_is_numbered_when_issued_and_paid_in_parts(staff):
    draft = invoice(staff, "300", "700", issue=False)
    assert draft["number"] == "" and balance(staff, "Customers to pay us") == 0
    url = f"{A}/invoices/{draft['id']}"
    refused(post(staff, f"{url}/receive", receipt(staff)))
    found = ok(post(staff, f"{url}/issue"))
    assert found["number"] == "INV/2026-27/0001" and found["parties"]["sender"]["name"]
    refused(post(staff, f"{url}/issue"))
    refused(patch(staff, url, {"note": "No"}))
    assert balance(staff, "Customers to pay us") == 1000
    assert balance(staff, "Study materials") == -1000
    once = str(uuid.uuid4())
    for _ in range(2):  # pressed twice
        found = ok(post(staff, f"{url}/receive", receipt(staff, once=once)))
    assert (found["paid"], found["left"]) == ("400.00", "600.00")
    refused(post(staff, f"{url}/receive", receipt(staff, "600.01")))
    refused(post(staff, f"{url}/receive", receipt(staff, received_on="2027-01-01")))
    refused(post(staff, f"{url}/receive", receipt(staff, ledger=ledger(staff, "Rent"))))
    refused(post(staff, f"{url}/cancel", {"note": "x"}))
    [row] = ok(get(staff, f"{A}/received"))["results"]
    assert (row["party_name"], row["amount"]) == ("Green School", "400.00")
    assert balance(staff, "Bank account") == 400
    ok(post(staff, f"{A}/received/{row['id']}/undo", {"note": "Cheque bounced"}))
    refused(post(staff, f"{A}/received/{row['id']}/undo", {"note": "again"}))
    assert ok(get(staff, url))["left"] == "1000.00"
    assert balance(staff, "Bank account") == 0
    ok(post(staff, f"{url}/cancel", {"note": "Wrong customer"}))
    assert balance(staff, "Customers to pay us") == 0
    totals_match()


def test_invoice_numbers_have_no_gaps(staff):
    party = customer(staff)
    for n in (1, 2, 3):
        body = bill_body(staff, party, number="", on="Study materials")
        made = ok(post(staff, f"{A}/invoices", body), 201)
        found = ok(post(staff, f"{A}/invoices/{made['id']}/issue"))
        assert found["number"] == f"INV/2026-27/{n:04d}"


def test_quantities(staff):
    party = customer(staff)
    body = bill_body(staff, party, number="", on="Study materials")
    body["lines"][0] |= {"quantity": "2.5", "rate": "33.33"}
    found = ok(post(staff, f"{A}/invoices", body), 201)
    assert found["total"] == "83.33"


def test_lists_and_numbers_above_them(staff):
    found = posted_bill(staff)
    counts = ok(get(staff, f"{A}/bills/summary"))
    assert (counts["open"], counts["overdue"], counts["paid"]) == (1, 1, 0)
    assert ok(get(staff, f"{A}/bills", show="overdue"))["count"] == 1
    [row] = ok(get(staff, f"{A}/vendors"))["results"]
    assert row["left"] == "1000.00"
    board = ok(get(staff, f"{A}/dashboard"))
    assert board["vendors_to_pay"] == "1000.00" and board["late"] == {"bills": 1, "invoices": 0}
    entry = ok(get(staff, f"{A}/entries/{found['entry']}"))
    assert entry["bill"] == {"id": found["id"], "kind": "bill"}


def test_lists_ask_the_database_a_fixed_number_of_times(staff):
    party = vendor(staff)
    url = f"/api/v1/{A}/bills/"

    def queries():
        with CaptureQueriesContext(connection) as seen:
            assert staff.get(url).status_code == 200
        return len(seen)

    def more(n):
        made = ok(post(staff, f"{A}/bills", bill_body(staff, party, number=f"Q{n}")), 201)
        ok(post(staff, f"{A}/bills/{made['id']}/submit"))

    more(1)
    more(2)
    few = queries()
    for n in range(3, 8):
        more(n)
    assert queries() == few


# --- who may do what ---------------------------
def test_permissions(make_hr, academy, staff):
    bills = make_hr(academy, "bill.manage")
    found = bill(bills)
    found = ok(post(bills, f"{A}/bills/{found['id']}/submit"))
    for url in ("invoices", "customers", "received", "fees", "entries", "payouts"):
        assert get(bills, f"{A}/{url}").status_code == 403, url
    row = next(x for x in ok(get(bills, f"{A}/ledgers"))["results"] if x["name"] == "Bank account")
    assert row["balance"] is None and "account_number" not in row
    viewer = make_hr(academy, "books.view")
    ok(get(viewer, f"{A}/bills/{found['id']}"))
    assert post(viewer, f"{A}/bills/{found['id']}/cancel", {"note": "x"}).status_code == 403
    assert post(viewer, f"{A}/vendors", {"name": "X"}).status_code == 403
    ok(decide(staff, found))
    assert post(bills, f"{A}/bills/{found['id']}/cancel", {"note": "x"}).status_code == 403


def test_another_academy_sees_and_uses_nothing(api_for, make_academy, staff):
    mine, sold = posted_bill(staff), invoice(staff)
    other = api_for(make_academy(2))
    for url in ("bills", "invoices", "vendors", "customers", "received", "fees", "entries"):
        assert ok(get(other, f"{A}/{url}"))["count"] == 0, url
    for url in (f"bills/{mine['id']}", f"invoices/{sold['id']}", f"vendors/{mine['party']}",
                f"entries/{mine['entry']}"):  # fmt: skip
        assert get(other, f"{A}/{url}").status_code == 404, url
    assert post(other, f"{A}/bills/{mine['id']}/pay", {"amount": "1"}).status_code == 404
    own = bill_body(other, vendor(other))
    theirs = {**own, "party": mine["party"]}
    assert post(other, f"{A}/bills", theirs).status_code == 400
    wrong = {**own, "lines": lines(staff, "Rent", "5")}
    assert post(other, f"{A}/bills", wrong).status_code == 400


# --- bank accounts ---------------------------
def test_a_bank_account_is_added_without_knowing_the_chart(staff):
    body = {"name": "Federal Bank", "bank_name": "Federal Bank", "account_number": "123456789012",
            "ifsc": "FDRL0001234"}  # fmt: skip
    found = ok(post(staff, f"{A}/ledgers/bank", body), 201)
    assert (found["code"], found["money"], found["group_name"]) == ("1003", "bank", "Cash and bank")
    assert post(staff, f"{A}/ledgers/bank", {**body, "name": "B", "ifsc": "X"}).status_code == 400
    bad = {**body, "name": "B", "account_number": "12"}
    assert post(staff, f"{A}/ledgers/bank", bad).status_code == 400
    assert ok(get(staff, f"{A}/ledgers", money=1))["count"] == 3
    names = [x["name"] for x in ok(get(staff, f"{A}/ledgers", lines=1, page_size=100))["results"]]
    assert "Rent" in names and not {"Federal Bank", "Vendors to pay"} & set(names)


# --- details of a payment ---------------------------
def test_a_salary_payment_is_explained_without_naming_salaries(staff, make_hr, academy):
    pay(staff, make_hr(academy).employee, 20000)
    run = start(staff)
    ok(post(staff, f"hr/payroll/{run['id']}/approve"))
    [payment] = ok(get(staff, f"{A}/payouts"))["results"]
    found = ok(get(staff, f"{A}/payouts/{payment['id']}"))
    amounts = [Decimal(f["value"]) for f in found["facts"]]
    assert sum(amounts) == Decimal(found["amount"])
    assert [e["type"] for e in found["entries"]] == ["journal"]


# --- student fees ---------------------------
@pytest.fixture
def make_payment(staff, academy, make_member, make_course, tenant):
    """A student's payment at a given time, for a course they are in."""
    course = make_course(academy, "Piano", name="Monthly", type="monthly", price=Decimal("1500"))
    body = body_for(make_member(academy), course, tenant, method="upi", reference="UPI-1")
    ok(post(staff, "enrollments", body), 201)
    with tenant(academy):
        enrollment = Enrollment.objects.get()
        Payment.objects.all().delete()

    def make(amount, method, at):
        with tenant(academy):
            return Payment.objects.create(
                academy=academy, enrollment=enrollment, amount=amount, currency="INR",
                method=method, reference=f"{method}-{at:%d}", paid_at=at,
            )  # fmt: skip

    return make


def fee_body(api):
    return {
        "until": "2027-01-20", "bank": ledger(api, "Bank account"),
        "cash": ledger(api, "Cash in hand"), "income": ledger(api, "Tuition fees"),
    }  # fmt: skip


def test_fees_are_posted_only_when_asked_and_once(academy, staff, make_payment):
    make_payment("500", "cash", datetime(2027, 1, 3, tzinfo=UTC))
    make_payment("1500", "razorpay", datetime(2027, 1, 4, tzinfo=UTC))
    make_payment("900", "upi", datetime(2026, 2, 1, tzinfo=UTC))  # before the books began
    assert balance(staff, "Tuition fees") == 0
    counts = ok(get(staff, f"{A}/fees/summary"))
    assert (counts["missing"], counts["posted"], counts["before"]) == (2, 0, 1)
    body = fee_body(staff)
    done = ok(post(staff, f"{A}/fees/post", body))
    assert done == {"posted": 2, "amount": "2000.00", "left": 0, "shut": 0}
    assert ok(post(staff, f"{A}/fees/post", body))["posted"] == 0
    assert balance(staff, "Tuition fees") == -2000
    assert (balance(staff, "Cash in hand"), balance(staff, "Bank account")) == (500, 1500)
    refused(post(staff, f"{A}/fees/post", {**body, "bank": body["cash"]}))
    refused(post(staff, f"{A}/fees/post", {**body, "income": ledger(staff, "Rent")}))
    totals_match()


def test_fees_of_locked_days_wait(academy, staff, make_payment):
    make_payment("500", "cash", datetime(2026, 12, 3, tzinfo=UTC))
    make_payment("700", "cash", datetime(2027, 1, 3, tzinfo=UTC))
    ok(post(staff, f"{A}/lock", {"until": "2026-12-31"}))
    body = fee_body(staff)
    done = ok(post(staff, f"{A}/fees/post", body))
    assert (done["posted"], done["shut"], done["left"]) == (1, 1, 0)


def test_whoever_approves_sees_the_whole_bill(staff, make_hr, academy, media_files):
    clerk, boss = make_hr(academy, "bill.manage"), make_hr(academy, "voucher.approve")
    found = bill(clerk, "600", "400")
    scan = SimpleUploadedFile("bill.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")
    ok(
        clerk.post(f"/api/v1/{A}/bills/{found['id']}/files/", {"file": scan}, format="multipart"),
        201,
    )
    found = ok(post(clerk, f"{A}/bills/{found['id']}/submit"))
    [row] = ok(get(boss, "my-hr/approvals"))["results"]
    assert "City Books" in row["summary"]
    seen = ok(get(boss, f"my-hr/approvals/{row['approval']['id']}"))["bill"]
    assert [x["amount"] for x in seen["lines"]] == ["600.00", "400.00"]
    assert boss.get(seen["files"][0]["link"]).status_code == 200
    assert decide(clerk, found).status_code in (403, 404, 409)
    ok(decide(boss, row))
    assert ok(get(clerk, f"{A}/bills/{found['id']}"))["status"] == "posted"


def test_payments_of_one_vendor_and_ledgers_of_one_type(api_for, make_academy, staff):
    for name in ("City Books", "Power Co"):
        party = vendor(staff, name)
        made = ok(post(staff, f"{A}/bills", bill_body(staff, party, "100")), 201)
        made = ok(post(staff, f"{A}/bills/{made['id']}/submit"))
        decide(staff, made)
        ok(post(staff, f"{A}/bills/{made['id']}/pay", {"amount": "100"}))
    rows = ok(get(staff, f"{A}/payouts", vendor=party["id"]))["results"]
    assert [x["payee"] for x in rows] == ["Power Co"]
    assert get(staff, f"{A}/payouts", vendor="x").status_code == 400
    banks = ok(get(staff, f"{A}/ledgers", type="bank"))["results"]
    assert banks and {x["money"] for x in banks} == {"bank"}
    other = api_for(make_academy(2))
    assert ok(get(other, f"{A}/payouts", vendor=party["id"]))["results"] == []
