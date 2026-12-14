import pytest
from django.core import mail
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounting.models import Account
from common.models import AuditLog
from home_auth.models import User
from notifications.services import broadcast
from tenants.models import PlatformPlan
from tenants.services import issue_invoice
from tests.conftest import PASSWORD

LISTS = ["academies", "plans", "subscriptions", "invoices", "users", "announcements", "audit",
         "discounts", "entries", "gst", "accounts", "categories"]  # fmt: skip
PAGES = [*LISTS, "dashboard", "system", "academy_new", "plan_new", "announcement_new",
         "accounting", "billing_settings", "discount_new", "entry_new", "account_new",
         "category_new"]  # fmt: skip


def url(name, *args):
    return reverse(f"adminpanel:{name}", args=args)


@pytest.mark.parametrize("name", PAGES)
def test_page_access(client, admin, name):
    assert client.get(url(name)).status_code == 302
    client.force_login(User.objects.create_user("x@example.com", PASSWORD, full_name="X"))
    assert client.get(url(name)).status_code == 403
    client.force_login(admin)
    assert client.get(url(name)).status_code == 200


ACTIONS = (
    "discount suspend reactivate cancel extend_trial change_plan invoice resend_invite reset_admin"
)


@pytest.mark.parametrize("name", ACTIONS.split())
def test_actions_are_protected_and_open(client, panel, academy, name):
    target = url(f"academy_{name}", academy.public_id)
    assert b"<html" not in panel.get(target, headers={"HX-Request": "true"}).content
    assert b"<html" in panel.get(target).content
    client.logout()
    assert client.post(target).status_code == 302


@pytest.mark.parametrize("name", LISTS)
def test_query_count_does_not_grow(panel, admin, make_academy, name):
    """MAIN RULE: no N+1. 24 rows must cost exactly as many queries as 2."""

    def add(numbers):
        for n in numbers:
            issue_invoice(make_academy(n), actor=admin)
            broadcast(actor=admin, subject=f"Note {n}", body="x")

    def count() -> int:
        with CaptureQueriesContext(connection) as queries:
            assert panel.get(url(name)).status_code == 200
        return len(queries)

    add(range(2))
    count()  # warm up the session
    few = count()
    add(range(2, 24))
    assert count() == few <= 8


def test_dashboard_query_budget(panel, make_academy, django_assert_max_num_queries):
    for n in range(6):
        make_academy(n)
    with django_assert_max_num_queries(13):
        panel.get(url("dashboard"))


def test_lists_are_paginated(panel, make_academy):
    for n in range(27):
        make_academy(n)
    page = panel.get(url("academies"))
    assert len(page.context["object_list"]) == 25
    assert len(panel.get(url("academies") + "?page=2").context["object_list"]) == 2
    assert panel.get(url("academies") + "?page=999").context["page_obj"].number == 2
    assert panel.get(url("academies") + "?page=junk").status_code == 200
    partial = panel.get(url("academies") + "?page=2", headers={"HX-Request": "true"})
    assert b"<html" not in partial.content and b"page=1" in partial.content
    html = panel.get(url("academies") + "?q=bright&sort=name").content
    assert b"q=bright&amp;sort=name&amp;page=2" in html


def test_search_filter_and_sort(panel, make_academy):
    make_academy(1)
    make_academy(2)
    get = lambda q: [a.name for a in panel.get(url("academies") + q).context["object_list"]]  # noqa: E731
    assert get("?q=anita2") == ["Bright Minds 2"]
    assert get("?status=active") == []
    assert get("?sort=name") == ["Bright Minds 1", "Bright Minds 2"]
    assert get("?sort=-name")[0] == "Bright Minds 2"
    assert len(get("?sort=owner__password&status=bogus&plan=abc")) == 2


def test_csv_neutralises_formulas(panel, make_academy):
    academy = make_academy(1)
    type(academy).objects.filter(pk=academy.pk).update(name="=HYPERLINK(1)")
    body = b"".join(panel.get(url("academies") + "?export=csv").streaming_content)
    assert b"'=HYPERLINK" in body


def test_suspend_needs_the_right_password(panel, academy):
    target = url("academy_suspend", academy.public_id)
    panel.post(target, {"reason": "abuse", "password": "wrong"})
    academy.refresh_from_db()
    assert academy.status == "trial"
    r = panel.post(
        target, {"reason": "abuse", "password": PASSWORD}, headers={"HX-Request": "true"}
    )
    academy.refresh_from_db()
    assert academy.status == "suspended" and "HX-Redirect" in r.headers
    log = AuditLog.objects.get(action="academy.suspended")
    assert log.reason == "abuse" and log.ip == "127.0.0.1"
    assert log.before == {"status": "trial"} and log.after == {"status": "suspended"}


def test_business_errors_show_in_the_dialog(panel, academy):
    r = panel.post(url("academy_reactivate", academy.public_id), {"reason": "x"})
    assert b"not suspended" in r.content


def test_full_billing_flow(panel, academy):
    assert b"5,898.82" in panel.get(url("academy_invoice", academy.public_id)).content
    panel.post(url("academy_invoice", academy.public_id))
    invoice = academy.invoices.get()
    page = panel.get(url("invoice", invoice.public_id)).content
    assert b"Tax invoice" in page and b"32ABCDE1234F1Z5" in page and b"CGST 9%" in page
    type(academy.subscription).objects.update(trial_ends_at=timezone.now())
    bank = Account.objects.get(name="Bank")
    target = url("invoice_paid", invoice.public_id)
    data = {"reference": "UPI-77", "account": bank.pk, "paid_on": "2999-01-01"}
    assert b"future" in panel.post(target, data).content
    assert panel.post(target, {**data, "paid_on": timezone.localdate()}).status_code == 302
    academy.refresh_from_db()
    assert academy.status == "active"
    for tab in ["overview", "users", "invoices", "audit"]:
        assert panel.get(url("academy", academy.public_id) + f"?tab={tab}").status_code == 200
    assert panel.get(url("invoices") + f"?q={invoice.number}").context["object_list"]
    stats = panel.get(url("dashboard")).context["stats"]
    assert stats["mrr"] == academy.subscription.plan_price.amount


def test_edit_academy_and_audit(panel, academy):
    r = panel.post(
        url("academy_edit", academy.public_id),
        {"name": "New", "slug": "new-slug", "country": "UAE", "timezone": "Asia/Dubai",
         "currency": "AED"},
    )  # fmt: skip
    assert r.status_code == 302
    log = AuditLog.objects.get(action="academy.updated")
    assert log.before["name"] == "Bright Minds 1" and log.after["name"] == "New"


def plan_data(*prices, **extra):
    data = {"name": "Max", "code": "max", "max_students": 1, "max_trainers": 1, "storage_gb": 1,
            "live_hours_month": 1, "transaction_fee_percent": 1, "is_active": "on",
            "prices-TOTAL_FORMS": len(prices), "prices-INITIAL_FORMS": 0, **extra}  # fmt: skip
    for n, price in enumerate(prices):
        data |= {f"prices-{n}-{k}": v for k, v in price.items()}
    return data


def test_plan_with_any_billing_period(panel):
    rows = [{"months": 3, "amount": 900, "is_active": "on"},
            {"months": 18, "amount": 5000, "is_active": "on"}]  # fmt: skip
    bad = [
        plan_data(*rows, transaction_fee_percent=101),
        plan_data(),
        plan_data(rows[0], rows[0]),
        plan_data({**rows[0], "months": 0}),
    ]
    for data in bad:
        assert panel.post(url("plan_new"), data).status_code == 200
    assert not PlatformPlan.objects.filter(code="max").exists()
    assert panel.post(url("plan_new"), plan_data(*rows)).status_code == 302
    plan = PlatformPlan.objects.get(code="max")
    assert [p.label for p in plan.prices.all()] == ["Quarterly", "Every 18 months"]
    ids = [p.pk for p in plan.prices.all()]
    edited = [{**rows[0], "id": ids[0], "amount": 999}, {**rows[1], "id": ids[1], "is_active": ""},
              {"months": 1, "amount": 350, "is_active": "on"}]  # fmt: skip
    r = panel.post(
        url("plan", plan.public_id), plan_data(*edited, name="Top", **{"prices-INITIAL_FORMS": 2})
    )
    assert r.status_code == 302
    log = AuditLog.objects.get(action="plan.updated").after
    assert log["name"] == "Top"
    assert log["prices"] == {"Monthly": "350.00", "Quarterly": "999.00", "Every 18 months": "off"}


def test_broadcast(panel, make_academy, django_capture_on_commit_callbacks):
    make_academy(1)
    make_academy(2)
    mail.outbox.clear()
    with django_capture_on_commit_callbacks(execute=True):
        panel.post(url("announcement_new"), {"subject": "Hi", "body": "Hello", "status": "trial"})
    assert len(mail.outbox) == 2 and all(len(m.to) == 1 for m in mail.outbox)


def test_lock_and_unlock_user(panel, admin, academy):
    owner = academy.owner
    ok = {"reason": "x", "password": PASSWORD}
    panel.post(url("user_lock", owner.public_id), ok)
    owner.refresh_from_db()
    assert not owner.is_active
    panel.post(url("user_unlock", owner.public_id), ok)
    owner.refresh_from_db()
    assert owner.is_active
    panel.post(url("user_lock", admin.public_id), ok)
    admin.refresh_from_db()
    assert admin.is_active


def test_user_content_is_escaped(panel, academy):
    type(academy).objects.filter(pk=academy.pk).update(name="<script>x</script>")
    for target in [url("academies"), url("academy", academy.public_id)]:
        assert b"<script>x" not in panel.get(target).content
    assert "default-src 'self'" in panel.get(url("academies")).headers["Content-Security-Policy"]
