from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils import timezone

from accounting import selectors as books
from accounting.models import Account, Category, Entry
from accounting.services import save_entry, void_entry
from common.dates import financial_year, financial_year_label
from common.exceptions import BusinessError
from common.gst import calculate
from tenants import services
from tenants.billing import next_invoice_number
from tenants.models import Academy, BillingSettings, Discount, PlatformInvoice
from tenants.selectors import monthly_recurring_revenue
from tests.test_lifecycle import pay, reload, settle, shift_trial

D = Decimal


def url(name, *args):
    return reverse(f"adminpanel:{name}", args=args)


def issue(academy, admin):
    return services.issue_invoice(reload(academy), actor=admin)


# --- GST arithmetic ---
@pytest.mark.parametrize(
    ("price", "inclusive", "same_state", "taxable", "cgst", "igst", "total"),
    [
        ("1000", False, True, "1000.00", "90.00", "0.00", "1180.00"),
        ("1000", False, False, "1000.00", "0.00", "180.00", "1180.00"),
        ("1180", True, True, "1000.00", "90.00", "0.00", "1180.00"),
        ("1180", True, False, "1000.00", "0.00", "180.00", "1180.00"),
        ("0", False, True, "0.00", "0.00", "0.00", "0.00"),
    ],
)
def test_gst(price, inclusive, same_state, taxable, cgst, igst, total):
    g = calculate(D(price), D("18"), inclusive=inclusive, same_state=same_state)
    assert (g.taxable, g.cgst, g.sgst, g.igst, g.total) == tuple(
        map(D, (taxable, cgst, cgst, igst, total))
    )


@pytest.mark.parametrize("cents", range(99900, 100000, 7))
@pytest.mark.parametrize("same_state", [True, False])
def test_inclusive_total_is_always_exactly_the_price(cents, same_state):
    price = D(cents) / 100
    g = calculate(price, D("18"), inclusive=True, same_state=same_state)
    assert g.total == price and g.cgst == g.sgst


def test_financial_year():
    assert financial_year(date(2027, 3, 31)) == (date(2026, 4, 1), date(2027, 3, 31))
    assert financial_year_label(date(2027, 4, 1)) == "27-28"


# --- invoices ---
def test_invoice_numbers_run_in_order_and_restart_each_year(db):
    days = [date(2027, 3, 30), date(2027, 3, 31), date(2027, 4, 1)]
    numbers = [next_invoice_number("BA", d) for d in days]
    assert numbers == ["BA/26-27/00001", "BA/26-27/00002", "BA/27-28/00001"]
    assert all(len(n) <= 16 for n in numbers)


def test_invoice_needs_gst_details(academy, admin):
    BillingSettings.objects.all().delete()
    with pytest.raises(BusinessError, match="Billing settings"):
        issue(academy, admin)
    assert not PlatformInvoice.objects.exists()


@pytest.mark.parametrize(
    ("country", "state", "igst"),
    [("India", "32", False), ("India", "27", True), ("India", "", False), ("UAE", "", True)],
)
def test_gst_type_follows_the_state(academy, admin, country, state, igst):
    Academy.objects.update(country=country, state=state)
    invoice = issue(academy, admin)
    assert bool(invoice.igst) is igst and bool(invoice.cgst) is not igst
    assert invoice.total == D("5898.82")


def test_inclusive_setting(academy, admin):
    BillingSettings.objects.update(prices_include_gst=True)
    invoice = issue(academy, admin)
    assert invoice.total == D("4999.00") and invoice.tax > 0


def test_old_invoices_do_not_change_with_settings(academy, admin):
    invoice = issue(academy, admin)
    BillingSettings.objects.update(legal_name="Renamed", gst_rate=5)
    Academy.objects.update(gstin="27ABCDE1234F1Z5")
    invoice.refresh_from_db()
    assert invoice.seller["name"] == "ByteBoot" and invoice.gst_rate == 18
    assert invoice.buyer["gstin"] == ""


# --- discounts ---
def give(academy, admin, **kwargs):
    d = Discount.objects.create(name="Launch", **kwargs)
    d.refresh_from_db()  # real decimals
    services.set_discount(reload(academy), d, actor=admin, reason="offer")
    return d


def test_percent_discount_comes_off_before_gst(academy, admin):
    give(academy, admin, type="percent", value=10)
    invoice = issue(academy, admin)
    assert invoice.discount_amount == D("499.90") and invoice.amount == D("4499.10")
    assert invoice.total == D("5308.94")


def test_flat_discount_never_goes_below_zero(academy, admin):
    give(academy, admin, type="flat", value=99999)
    invoice = issue(academy, admin)
    assert invoice.total == 0
    settle(invoice, admin)
    assert not Entry.objects.exists()


def test_discount_runs_out_and_void_gives_it_back(academy, admin):
    give(academy, admin, type="percent", value=50, invoices=1)
    first = issue(academy, admin)
    assert first.discount_amount and reload(academy).subscription.discount_left == 0
    services.void_invoice(first, actor=admin, reason="typo")
    second = issue(academy, admin)
    assert second.discount_amount
    settle(second, admin)
    assert not issue(academy, admin).discount_amount


def test_expired_or_inactive_discount_cannot_be_given(academy, admin):
    old = timezone.localdate() - timedelta(days=1)
    with pytest.raises(BusinessError):
        give(academy, admin, value=5, valid_until=old)


def test_discount_can_be_removed(academy, admin):
    give(academy, admin, value=5)
    services.set_discount(reload(academy), None, actor=admin, reason="over")
    assert not issue(academy, admin).discount_amount


@pytest.mark.parametrize(("inclusive", "expected"), [(False, "2499.50"), (True, "2118.22")])
def test_mrr_uses_discount_and_ignores_gst(academy, admin, inclusive, expected):
    shift_trial(academy, hours=-1)
    pay(academy, admin)
    give(academy, admin, type="percent", value=50)
    BillingSettings.objects.update(prices_include_gst=inclusive)
    assert monthly_recurring_revenue() == D(expected)


# --- accounting ---
def entry(admin, category, amount, tax=0, day=None):
    return save_entry(
        Entry(
            date=day or timezone.localdate(),
            category=Category.objects.get(name=category),
            account=Account.objects.get(name="Bank"),
            party="Someone",
            amount=D(amount),
            tax=D(tax),
        ),
        actor=admin,
    )


def this_year():
    return books.overview(*financial_year(timezone.localdate()))


def test_books_add_up(academy, admin):
    pay(academy, admin)  # 4999.00 + 899.82 GST
    entry(admin, "Rent", "1180", "180")
    entry(admin, "GST paid to government", "500")
    entry(admin, "Owner money in", "10000")
    old = entry(admin, "Rent", "777", day=timezone.localdate() - timedelta(days=800))
    void = entry(admin, "Marketing", "333")
    void_entry(void, actor=admin, reason="mistake")
    o = this_year()
    assert (o["income"], o["expense"], o["profit"]) == (D("4999"), D("1000"), D("3999"))
    assert (o["gst_collected"], o["gst_paid"], o["gst_due"]) == (D("899.82"), D("180"), D("719.82"))
    bank = books.accounts_with_balance().get(name="Bank")
    assert bank.balance == D("5898.82") - 1180 - 500 + 10000 - old.amount


def test_payment_is_booked_once_and_locked(academy, admin):
    pay(academy, admin)
    booked = Entry.objects.get()
    assert booked.kind == "income" and booked.amount == D("5898.82")
    with pytest.raises(BusinessError):
        save_entry(booked, actor=admin)
    with pytest.raises(BusinessError):
        void_entry(booked, actor=admin, reason="x")


def test_void_invoices_leave_the_gst_report(panel, academy, admin):
    services.void_invoice(issue(academy, admin), actor=admin, reason="x")
    issue(academy, admin)
    page = panel.get(url("gst"))
    assert len(page.context["object_list"]) == 1
    assert page.context["totals"]["tax"] == D("899.82")
    csv = b"".join(panel.get(url("gst") + "?export=csv").streaming_content)
    assert csv.count(b"BA/") == 1
    assert not panel.get(url("gst") + "?date_to=2020-01-01&date_from=2019-01-01").context[
        "object_list"
    ]


# --- panel screens ---
def test_billing_settings_page(panel):
    data = {"legal_name": "X", "gstin": "32ABCDE1234F1Z5", "address": "Kochi", "state": "27",
            "gst_rate": 18, "prices_include_gst": "True", "sac_code": "998315",
            "invoice_prefix": "BA"}  # fmt: skip
    assert b"different state" in panel.post(url("billing_settings"), data).content
    assert panel.post(url("billing_settings"), {**data, "state": "32"}).status_code == 302
    assert BillingSettings.load().is_ready and BillingSettings.load().prices_include_gst


def test_discount_pages(panel, academy):
    data = {"name": "Diwali", "type": "percent", "value": "101", "is_active": "on"}
    assert b"more than 100" in panel.post(url("discount_new"), data).content
    panel.post(url("discount_new"), {**data, "value": "20"})
    d = Discount.objects.get()
    assert panel.get(url("discount", d.public_id)).status_code == 200
    panel.post(url("academy_discount", academy.public_id), {"discount": d.pk, "reason": "x"})
    assert reload(academy).subscription.discount == d
    assert b"Diwali (20% off)" in panel.get(url("academy", academy.public_id)).content


def test_entry_pages(panel, admin):
    data = {"date": "2026-12-01", "category": Category.objects.get(name="Rent").pk,
            "party": "Landlord", "account": Account.objects.get(name="Cash").pk,
            "amount": "100", "tax": "100"}  # fmt: skip
    assert b"less than the total" in panel.post(url("entry_new"), data).content
    panel.post(url("entry_new"), {**data, "tax": "0"})
    e = Entry.objects.get()
    assert e.kind == "expense" and e.created_by == admin
    panel.post(url("entry", e.public_id), {**data, "tax": "0", "amount": "150"})
    e.refresh_from_db()
    assert e.amount == 150
    subscription = Category.objects.get(code="subscription")
    r = panel.post(url("entry_new"), {**data, "tax": "0", "category": subscription.pk})
    assert r.status_code == 200 and Entry.objects.count() == 1
    from tests.conftest import PASSWORD

    panel.post(url("entry_void", e.public_id), {"reason": "x", "password": PASSWORD})
    e.refresh_from_db()
    assert e.is_void and panel.get(url("entry", e.public_id)).status_code == 404
    assert panel.get(url("entries") + "?kind=expense&q=land").context["object_list"]


def test_state_is_required_for_india(panel, plan):
    from tests.test_onboarding import form_data

    r = panel.post(url("academy_new"), form_data(plan, state=""))
    assert "state" in r.context["form"].errors
    r = panel.post(url("academy_new"), form_data(plan, gstin="27ABCDE1234F1Z5"))
    assert "gstin" in r.context["form"].errors
