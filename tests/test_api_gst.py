# ruff: noqa: F811 - fixtures shared with the tests of bills and of HR
"""GST: on bills, invoices and fees, the figures of a return, and settling it."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from ledger.models import TaxLine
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
    refused,
)
from tests.test_api_trade import (  # noqa: F401
    A,
    customer,
    fee_body,
    make_payment,
    staff,
    totals_match,
    vendor,
)

KERALA, TAMIL = "32ABCDE1234F1Z5", "33ABCDE1234F1Z3"


@pytest.fixture
def gst(staff, academy):
    """Registered from December, in Kerala."""
    academy.gstin = KERALA
    academy.save()
    ok(patch(staff, f"{A}/settings", {"gst_from": "2026-12-01", "sac": "999293"}))
    return staff


def code(api, name="GST 18%"):
    return next(r["id"] for r in ok(get(api, f"{A}/tax-codes"))["results"] if r["name"] == name)


def line(api, rate, on, tax="GST 18%", **extra):
    return {"ledger": ledger(api, on), "detail": "Item", "rate": rate, "tax": code(api, tax),
            "hsn": "999293", **extra}  # fmt: skip


def sell(api, party, *lines, day="2026-12-10", issue=True, **extra):
    body = {"party": party["id"], "day": day, "due_on": day, "lines": list(lines), **extra}
    made = ok(post(api, f"{A}/invoices", body), 201)
    return ok(post(api, f"{A}/invoices/{made['id']}/issue")) if issue else made


def buy(api, party, *lines, number="B-1", day="2026-12-12", send=True, **extra):
    body = {"party": party["id"], "number": number, "day": day, "due_on": day,
            "lines": list(lines), **extra}  # fmt: skip
    made = ok(post(api, f"{A}/bills", body), 201)
    if not send:
        return made
    ok(decide(api, ok(post(api, f"{A}/bills/{made['id']}/submit"))))
    return ok(get(api, f"{A}/bills/{made['id']}"))


def page(api, on="2026-12-01"):
    return ok(get(api, f"{A}/gst", on=on))


# --- settings ---------------------------
def test_switching_on_needs_a_gstin(staff, academy):
    refused(patch(staff, f"{A}/settings", {"gst_from": "2026-12-01"}), "GSTIN")
    academy.gstin = KERALA
    academy.save()
    refused(patch(staff, f"{A}/settings", {"gst_from": "2020-01-01"}), "before the books")
    assert patch(staff, f"{A}/settings", {"gst_months": 2}).status_code == 400
    ok(patch(staff, f"{A}/settings", {"gst_from": "2026-12-01"}))
    sell(staff, customer(staff), line(staff, "100", "Other income"))
    refused(patch(staff, f"{A}/settings", {"gst_from": None}), "counted already")
    # Saving the same day again is no change.
    ok(patch(staff, f"{A}/settings", {"gst_from": "2026-12-01", "gst_months": 3}))


def test_rates_are_a_list_of_the_academy(gst):
    url = f"{A}/tax-codes"
    assert len(ok(get(gst, url))["results"]) == 6
    refused(post(gst, url, {"name": "GST 0", "kind": "taxable", "rate": "0"}), "percentage")
    refused(post(gst, url, {"name": "gst 18%", "kind": "taxable", "rate": "18"}), "already")
    made = ok(post(gst, url, {"name": "GST 12%", "kind": "taxable", "rate": "12",
                              "last": "2025-09-21"}), 201)  # fmt: skip
    old = sell(gst, customer(gst), line(gst, "100", "Other income", "GST 12%"), issue=False)
    refused(post(gst, f"{A}/invoices/{old['id']}/issue"), "not in use")
    refused(patch(gst, f"{url}/{made['id']}", {"rate": "13"}), "used")
    ok(patch(gst, f"{url}/{made['id']}", {"name": "GST 12% (old)"}))
    refused(gst.delete(f"/api/v1/{url}/{made['id']}/"), "used")


def test_without_registration_nothing_changes(staff):
    party = customer(staff)
    body = {"party": party["id"], "day": "2026-12-10", "due_on": "2026-12-10",
            "lines": [line(staff, "100", "Other income")]}  # fmt: skip
    refused(post(staff, f"{A}/invoices", body), "not registered")
    body["lines"][0]["tax"] = None
    made = ok(post(staff, f"{A}/invoices", body), 201)
    done = ok(post(staff, f"{A}/invoices/{made['id']}/issue"))
    assert (done["total"], done["taxable"], done["parties"]["is_registered"]) == (
        "100.00", "100.00", False,
    )  # fmt: skip
    assert page(staff) == {"is_on": False}


# --- invoices ---------------------------
def test_an_invoice_in_the_same_state(gst):
    done = sell(gst, customer(gst), line(gst, "1000", "Study materials"),
                line(gst, "500", "Other income", "Exempt"))  # fmt: skip
    assert [done[k] for k in ("taxable", "cgst", "sgst", "igst", "total")] == [
        "1500.00", "90.00", "90.00", "0.00", "1680.00",
    ]  # fmt: skip
    assert balance(gst, "CGST collected") == balance(gst, "SGST collected") == -90
    assert balance(gst, "Customers to pay us") == 1680
    assert balance(gst, "Study materials") == -1000
    assert done["parties"]["sender"]["gstin"] == KERALA
    assert [x["rate"] for x in done["tax_lines"]] == ["0.00", "18.00"]
    totals_match()


def test_an_invoice_to_another_state_has_igst(gst):
    done = sell(gst, customer(gst, gstin=TAMIL), line(gst, "1000", "Other income"))
    assert (done["igst"], done["cgst"], done["total"]) == ("180.00", "0.00", "1180.00")
    assert done["parties"]["place_name"] == "Tamil Nadu"
    # The place can be chosen, such as a workshop held here.
    here = sell(gst, customer(gst, "B", gstin=TAMIL), line(gst, "100", "Other income"), place="32")
    assert (here["igst"], here["cgst"]) == ("0.00", "9.00")


def test_prices_that_contain_gst_and_rounding(gst):
    done = sell(gst, customer(gst), line(gst, "999", "Other income"), inclusive=True)
    assert done["total"] == "999.00"
    assert Decimal(done["taxable"]) + 2 * Decimal(done["cgst"]) == 999
    rounded = sell(gst, customer(gst, "B"), line(gst, "99.50", "Other income"), round_off="-0.42")
    assert rounded["total"] == "117.00"
    assert balance(gst, "Rounding") == Decimal("0.42")
    totals_match()


def test_what_an_invoice_needs_for_gst(gst):
    party = customer(gst)
    for lines, words in (
        ([line(gst, "1", "Other income", hsn="")], "HSN or SAC"),
        ([{"ledger": ledger(gst, "Other income"), "detail": "x", "rate": "1"}], "GST of each line"),
        ([line(gst, "1", "GST to pay")], "what it is for"),
    ):
        made = sell(gst, party, *lines, issue=False)
        refused(post(gst, f"{A}/invoices/{made['id']}/issue"), words)
    abroad = customer(gst, "Abroad", state="96")
    made = sell(gst, abroad, line(gst, "1", "Other income"), issue=False)
    refused(post(gst, f"{A}/invoices/{made['id']}/issue"), "other countries")


def test_a_printed_invoice_keeps_its_parties(gst, academy):
    party = customer(gst, address="Kochi")
    done = sell(gst, party, line(gst, "100", "Other income"))
    ok(patch(gst, f"{A}/customers/{party['id']}", {"address": "Elsewhere", "gstin": TAMIL}))
    again = ok(get(gst, f"{A}/invoices/{done['id']}"))
    assert again["parties"]["to"]["address"] == "Kochi"
    assert again["parties"]["to"]["gstin"] == ""


def test_changing_the_customer_works_the_gst_out_again(gst):
    made = sell(gst, customer(gst), line(gst, "100", "Other income"), issue=False)
    other = customer(gst, "Chennai School", gstin=TAMIL)
    now = ok(patch(gst, f"{A}/invoices/{made['id']}", {"party": other["id"]}))
    assert (now["igst"], now["cgst"], now["total"]) == ("18.00", "0.00", "118.00")


# --- bills ---------------------------
def test_gst_of_a_bill_is_claimed_or_is_part_of_the_cost(gst):
    party = vendor(gst, gstin=KERALA)
    done = buy(gst, party, line(gst, "1000", "Teaching materials"),
               line(gst, "200", "Rent", claim=False))  # fmt: skip
    assert (done["total"], done["left"]) == ("1416.00", "1416.00")
    assert balance(gst, "Teaching materials") == 1000
    assert balance(gst, "Rent") == 236  # with its own GST
    assert balance(gst, "CGST to claim") == balance(gst, "SGST to claim") == 90
    assert balance(gst, "Vendors to pay") == -1416
    assert done["credit"] == {"amount": "180.00", "month": "2026-12-01", "held": False}
    totals_match()


def test_a_vendor_without_a_gstin_cannot_charge_gst(gst):
    made = buy(gst, vendor(gst), line(gst, "100", "Rent"), send=False)
    refused(post(gst, f"{A}/bills/{made['id']}/submit"), "GSTIN")


def test_gst_of_another_state_is_never_claimed(gst):
    """A hotel in Chennai charges CGST and SGST of Tamil Nadu."""
    hotel = vendor(gst, gstin=TAMIL)
    done = buy(gst, hotel, line(gst, "1000", "Transport"), place="33")
    assert (done["cgst"], done["igst"], done["credit"]) == ("90.00", "0.00", None)
    assert balance(gst, "Transport") == 1180


def test_reverse_charge(gst):
    """Software from abroad: the vendor gets the price, and we owe the GST."""
    abroad = vendor(gst, "Cloud Inc", state="96")
    done = buy(gst, abroad, line(gst, "1000", "Software and hosting"), reverse_charge=True)
    assert (done["total"], done["igst"]) == ("1000.00", "180.00")
    assert balance(gst, "Vendors to pay") == -1000
    assert balance(gst, "GST on reverse charge") == -180
    assert balance(gst, "IGST to claim") == 180
    found = page(gst)["figures"]
    # It is paid in money, and its credit cannot pay itself.
    assert (found["reverse_cash"], found["to_pay"], found["left"]["igst"]) == (
        "180.00", "180.00", "180.00",
    )  # fmt: skip
    assert found["bought_import"]["igst"] == "180.00"
    totals_match()


# --- fees ---------------------------
def test_fees_contain_their_gst(gst, make_payment):
    make_payment("1180", "upi", datetime(2026, 11, 5, tzinfo=UTC))  # before the registration
    make_payment("1180", "upi", datetime(2026, 12, 5, tzinfo=UTC))
    body = fee_body(gst)
    refused(post(gst, f"{A}/fees/post", body), "GST of these fees")
    assert ok(post(gst, f"{A}/fees/post", {**body, "tax": code(gst)}))["posted"] == 2
    assert balance(gst, "Tuition fees") == -2180
    assert balance(gst, "CGST collected") == -90
    [small] = ok(get(gst, f"{A}/gst/sales", **{"from": "2026-12-01", "to": "2026-12-31"}))["small"]
    assert (small["taxable"], small["place_name"]) == ("1000.00", "Kerala")
    totals_match()


def test_fees_added_without_gst_are_found_and_undone(gst, staff, academy, make_payment, tenant):
    make_payment("1180", "upi", datetime(2026, 12, 5, tzinfo=UTC))
    with tenant(academy):
        from ledger.models import Books

        Books.objects.update(gst_from=None)
    ok(post(gst, f"{A}/fees/post", fee_body(gst)))
    ok(patch(gst, f"{A}/settings", {"gst_from": "2026-12-01"}))
    assert page(gst)["posted_without"] == 1
    [fee] = ok(get(gst, f"{A}/fees"))["results"]
    ok_ = post(gst, f"{A}/fees/{fee['id']}/undo", {"note": "Without GST"})
    assert ok_.status_code == 204
    refused(post(gst, f"{A}/fees/{fee['id']}/undo", {"note": "x"}), "not in the books")
    assert balance(gst, "Tuition fees") == 0
    ok(post(gst, f"{A}/fees/post", {**fee_body(gst), "tax": code(gst)}))
    assert balance(gst, "Tuition fees") == -1000
    assert page(gst)["posted_without"] == 0


# --- the return ---------------------------
def settle(api, first="2026-12-01"):
    return post(api, f"{A}/gst-returns", {"first": first})


def test_a_month_is_settled_paid_and_filed(gst):
    sell(gst, customer(gst), line(gst, "1000", "Other income"))
    sell(gst, customer(gst, "B", gstin=TAMIL), line(gst, "1000", "Other income"))
    buy(gst, vendor(gst, gstin=KERALA), line(gst, "1500", "Rent"))
    found = page(gst)
    f = found["figures"]
    assert f["sales"]["taxable"] == "2000.00"
    assert f["credit"] == {"cgst": "135.00", "sgst": "135.00", "igst": "0.00"}
    # 90 each pays CGST and SGST, and the other 45 each pays IGST.
    assert f["cash"] == {"cgst": "0.00", "sgst": "0.00", "igst": "90.00"}
    assert found["can_settle"] and found["due"]["gstr3b"] == "2027-01-20"
    done = ok(settle(gst), 201)
    assert done["to_pay"] == "90.00"
    assert page(gst)["payable"]["left"] == "90.00"  # until the payment is recorded
    assert balance(gst, "GST to pay") == -90
    for name in ("CGST collected", "IGST collected", "CGST to claim", "SGST to claim"):
        assert balance(gst, name) == 0, name
    refused(settle(gst), "January 2027")
    refused(settle(gst, "2027-01-01"), "not over")
    after = page(gst)
    assert after["return"]["id"] == done["id"] and after["figures"]["to_pay"] == "90.00"
    url = f"{A}/gst-returns/{done['id']}"
    refused(post(gst, f"{url}/filed", {"filed_on": "2026-12-31"}), "after the period")
    ok(post(gst, f"{url}/filed", {"filed_on": "2027-01-19", "reference": "AA32"}))
    refused(post(gst, f"{url}/reopen", {"note": "x"}), "filed")
    totals_match()


def test_a_settled_month_does_not_change(gst, make_payment):
    sold = sell(gst, customer(gst), line(gst, "1000", "Other income"))
    done = ok(settle(gst), 201)
    refused(post(gst, f"{A}/invoices/{sold['id']}/cancel", {"note": "x"}), "credit note")
    late = sell(gst, customer(gst, "B"), line(gst, "5", "Other income"), issue=False)
    refused(post(gst, f"{A}/invoices/{late['id']}/issue"), "settled")
    # A vendor's bill that comes late counts in the next month.
    bill = buy(gst, vendor(gst, gstin=KERALA), line(gst, "100", "Rent"))
    assert bill["credit"]["month"] == "2027-01-01"
    make_payment("118", "upi", datetime(2026, 12, 5, tzinfo=UTC))
    left = ok(post(gst, f"{A}/fees/post", {**fee_body(gst), "tax": code(gst)}))
    assert (left["posted"], left["shut"]) == (0, 1)
    assert page(gst)["figures"]["to_pay"] == "180.00"
    gone = post(gst, f"{A}/gst-returns/{done['id']}/reopen", {"note": "A bill was forgotten"})
    assert gone.status_code == 204
    assert balance(gst, "CGST collected") == -90 and balance(gst, "GST to pay") == 0
    ok(post(gst, f"{A}/invoices/{sold['id']}/cancel", {"note": "x"}))
    assert page(gst)["figures"]["sales"]["taxable"] == "0.00"
    totals_match()


def test_credit_goes_on_to_the_next_month_and_can_wait(gst):
    bill = buy(gst, vendor(gst, gstin=KERALA), line(gst, "1000", "Rent"))
    other = buy(gst, vendor(gst, "C", gstin=KERALA), line(gst, "100", "Rent"), number="C-1")
    held = ok(post(gst, f"{A}/bills/{other['id']}/credit", {"held": True}))
    assert held["credit"]["held"] is True
    found = page(gst)["figures"]
    assert (found["bought"]["cgst"], found["left"]["cgst"]) == ("90.00", "90.00")
    ok(settle(gst), 201)
    refused(post(gst, f"{A}/bills/{bill['id']}/credit", {"held": True}), "settled")
    ok(post(gst, f"{A}/bills/{other['id']}/credit", {"held": False}))
    sell(gst, customer(gst), line(gst, "2000", "Other income"), day="2027-01-05")
    january = page(gst, "2027-01-05")["figures"]
    assert (january["before"]["cgst"], january["credit"]["cgst"]) == ("90.00", "99.00")
    assert january["cash"]["cgst"] == "81.00"
    assert balance(gst, "CGST to claim") == 99


def test_a_quarter(gst):
    ok(patch(gst, f"{A}/settings", {"gst_months": 3}))
    sell(gst, customer(gst), line(gst, "1000", "Other income"))
    found = page(gst)
    assert (found["first"], found["last"]) == ("2026-12-01", "2026-12-31")
    assert found["due"] == {"gstr1": "2027-01-13", "gstr3b": "2027-01-22"}
    ok(settle(gst), 201)
    now = page(gst, "2027-01-05")
    assert (now["first"], now["last"]) == ("2027-01-01", "2027-03-31")


def test_the_lists_of_gstr_1(gst):
    sell(gst, customer(gst, gstin=KERALA), line(gst, "1000", "Other income"))
    sell(gst, customer(gst, "Far", state="33"), line(gst, "200000", "Other income"))
    sell(gst, customer(gst, "Near"), line(gst, "300", "Other income"))
    gone = sell(gst, customer(gst, "Gone"), line(gst, "700", "Other income"))
    ok(post(gst, f"{A}/invoices/{gone['id']}/cancel", {"note": "x"}))
    span = {"from": "2026-12-01", "to": "2026-12-31"}
    counts = ok(get(gst, f"{A}/gst-lines/summary", side="sale", **span))
    assert {k: counts[k] for k in ("b2b", "b2cl", "b2cs", "free")} == {
        "b2b": 1, "b2cl": 1, "b2cs": 1, "free": 0,
    }  # fmt: skip
    found = ok(get(gst, f"{A}/gst/sales", **span))
    assert [(r["business"], r["taxable"]) for r in found["hsn"]] == [
        (True, "1000.00"), (False, "200300.00"),
    ]  # fmt: skip
    [numbers] = found["documents"]
    assert (numbers["count"], numbers["cancelled"]) == (4, 1)
    assert page(gst)["others"][0]["igst"] == "36000.00"
    file = ok(get(gst, f"{A}/gst-lines", side="sale", file=1, **span))
    assert len(file["text"].strip().splitlines()) == 4
    assert "999293" in ok(get(gst, f"{A}/gst/sales", file="hsn", **span))["text"]


# --- who ---------------------------
def test_permissions_and_other_academies(gst, make_hr, academy, api_for, make_academy, tenant):
    sell(gst, customer(gst), line(gst, "1000", "Other income"))
    viewer = make_hr(academy, "books.view")
    page(viewer)
    assert settle(viewer).status_code == 403
    assert post(viewer, f"{A}/tax-codes", {"name": "x"}).status_code == 403
    assert get(make_hr(academy, "bill.manage"), f"{A}/gst").status_code == 403
    done = ok(settle(gst), 201)
    other = api_for(make_academy(2))
    assert page(other) == {"is_on": False}
    assert get(other, f"{A}/gst/sales").status_code == 404
    assert ok(get(other, f"{A}/gst-returns"))["count"] == 0
    assert post(other, f"{A}/gst-returns/{done['id']}/reopen", {"note": "x"}).status_code == 404
    mine = {"party": customer(other)["id"], "day": "2027-01-10", "due_on": "2027-01-10",
            "lines": [line(gst, "1", "Other income")]}  # fmt: skip
    mine["lines"][0]["ledger"] = ledger(other, "Other income")
    assert post(other, f"{A}/invoices", mine).status_code == 400  # a rate of another academy
    with tenant(academy):
        assert TaxLine.objects.get().month == date(2026, 12, 1)
