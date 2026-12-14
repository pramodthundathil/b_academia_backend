import hashlib
import hmac
import json
from unittest.mock import patch

import pytest

from accounting.models import Entry
from common.models import AuditLog
from tenants import razorpay, services
from tenants.models import AcademySubscription, PlatformInvoice
from tests.test_lifecycle import reload, set_period_end, settle, start_paid

URL = "/api/v1/academy/invoices/"
HOOK = "/api/v1/webhooks/razorpay/"


def sign(message, secret):
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


class FakeRazorpay:
    """Stands in for `razorpay._call`."""

    def __init__(self):
        self.orders, self.items, self.calls, self.error = 0, [], [], None

    def __call__(self, path, body=None):
        self.calls.append(path)
        if path == "/orders":
            self.orders += 1
            self.amount = body["amount"]
            return {"id": f"order_{self.orders}"}
        if self.error:
            raise razorpay.GatewayError(self.error)
        if path.endswith("/capture"):
            return {**self.items[0], "status": "captured"}
        return {"items": self.items}

    def pay(self, id="pay_1", status="captured", **extra):
        payment = {"id": id, "order_id": f"order_{self.orders}", "status": status,
                   "amount": self.amount, "currency": "INR", **extra}  # fmt: skip
        self.items.append(payment)
        return payment


@pytest.fixture
def gateway():
    fake = FakeRazorpay()
    with patch("tenants.razorpay._call", fake):
        yield fake


@pytest.fixture
def invoice(academy, admin):
    return services.issue_invoice(reload(academy), actor=admin)


def pay(api, invoice):
    return api.post(f"{URL}{invoice.public_id}/pay/")


def confirm(api, invoice, payment_id="pay_1", order="order_1", secret="test_secret"):
    proof = {"payment_id": payment_id, "signature": sign(f"{order}|{payment_id}", secret)}
    return api.post(f"{URL}{invoice.public_id}/confirm/", proof, format="json")


def hook(client, payment, event="payment.captured", secret="hook_secret"):
    body = json.dumps({"event": event, "payload": {"payment": {"entity": payment}}})
    headers = {"X-Razorpay-Signature": sign(body, secret)}
    return client.post(HOOK, body, content_type="application/json", headers=headers)


def test_pay_and_confirm(api, invoice, gateway):
    data = pay(api, invoice).data
    assert data["order_id"] == "order_1" and data["amount"] == int(invoice.total * 100)
    assert data["key"] == "test_key" and "test_secret" not in str(data)
    gateway.pay()
    assert confirm(api, invoice).status_code == 200
    invoice.refresh_from_db()
    assert (invoice.status, invoice.payment_reference) == ("paid", "pay_1")
    entry = Entry.objects.get()
    assert entry.amount == invoice.total and entry.account.name == "Razorpay"
    assert confirm(api, invoice).status_code == 200  # again: no second entry
    assert Entry.objects.count() == 1
    assert pay(api, invoice).status_code == 409


def test_forged_signature_is_refused(api, invoice, gateway):
    pay(api, invoice)
    gateway.pay()
    assert confirm(api, invoice, secret="guess").status_code == 409
    invoice.refresh_from_db()
    assert invoice.status == "pending"


def test_signed_but_not_captured_is_not_paid(api, invoice, gateway):
    pay(api, invoice)
    gateway.pay(status="failed")
    assert confirm(api, invoice).status_code == 409
    assert not Entry.objects.exists()


def test_authorised_payment_is_captured(api, invoice, gateway):
    pay(api, invoice)
    gateway.pay(status="authorized")
    assert confirm(api, invoice).status_code == 200
    assert "/payments/pay_1/capture" in gateway.calls


def test_paying_again_reuses_the_order(api, invoice, gateway):
    pay(api, invoice)
    assert pay(api, invoice).data["order_id"] == "order_1" and gateway.orders == 1


def test_paid_but_window_closed_is_never_charged_twice(api, invoice, gateway):
    pay(api, invoice)
    gateway.pay()
    assert pay(api, invoice).data == {"paid": True}
    invoice.refresh_from_db()
    assert invoice.status == "paid"


def test_order_made_with_other_keys_is_replaced(api, invoice, gateway):
    pay(api, invoice)
    gateway.error = 400
    assert pay(api, invoice).data["order_id"] == "order_2"


def test_gateway_down(api, invoice, gateway):
    pay(api, invoice)
    gateway.error = 503
    assert pay(api, invoice).status_code == 409 and gateway.orders == 1


def test_not_set_up(api, invoice, settings):
    settings.RAZOR_KEY_SECRET = ""
    response = pay(api, invoice)
    assert response.status_code == 409 and "not set up" in response.data["error"]["message"]


def test_webhook_pays_once(api, client, invoice, gateway):
    pay(api, invoice)
    payment = gateway.pay()
    for event in ("payment.captured", "order.paid", "payment.captured"):
        assert hook(client, payment, event).status_code == 200
    confirm(api, invoice)
    invoice.refresh_from_db()
    assert invoice.status == "paid" and Entry.objects.count() == 1
    assert not AuditLog.objects.filter(action="invoice.payment_needs_refund").exists()


def test_webhook_needs_the_right_signature(api, client, invoice, gateway, settings):
    pay(api, invoice)
    payment = gateway.pay()
    assert hook(client, payment, secret="guess").status_code == 400
    settings.RAZOR_WEBHOOK_SECRET = ""
    assert hook(client, payment, secret="").status_code == 400
    invoice.refresh_from_db()
    assert invoice.status == "pending"


def test_webhook_ignores_unknown_orders(client, db):
    payment = {"id": "pay_9", "order_id": "other", "amount": 1, "currency": "INR"}
    assert hook(client, payment).status_code == 200
    assert hook(client, {**payment, "order_id": None}).status_code == 200


@pytest.mark.parametrize("extra", [{"amount": 100}, {"currency": "USD"}])
def test_wrong_money_is_not_accepted(api, client, invoice, gateway, extra):
    pay(api, invoice)
    hook(client, gateway.pay(**extra))
    invoice.refresh_from_db()
    assert invoice.status == "pending"


@pytest.mark.parametrize("closed_by", ["void", "bank"])
def test_money_for_a_closed_invoice_is_flagged_once(
    api, client, admin, invoice, gateway, closed_by
):
    pay(api, invoice)
    if closed_by == "void":
        services.void_invoice(invoice, actor=admin, reason="typo")
    else:
        settle(invoice, admin)
    payment = gateway.pay()
    hook(client, payment)
    hook(client, payment)
    assert AuditLog.objects.filter(action="invoice.payment_needs_refund").count() == 1


def test_suspended_academy_can_pay_and_comes_back(api, academy, admin, gateway):
    start_paid(academy, admin)
    set_period_end(academy, days=-1)
    services.run_lifecycle()
    set_period_end(academy, days=-30)
    services.run_lifecycle()
    assert reload(academy).status == "suspended"
    invoice = PlatformInvoice.objects.get(status="pending")
    assert pay(api, invoice).status_code == 200
    gateway.pay()
    assert confirm(api, invoice).status_code == 200
    assert reload(academy).status == "active"
    assert AcademySubscription.objects.get().status == "active"


@pytest.mark.parametrize("who", ["staff", "trainer", "student"])
def test_only_billing_managers_can_pay(api_for, academy, invoice, gateway, who):
    assert pay(api_for(academy, who), invoice).status_code == 403


def test_another_academy_cannot_pay(api_for, make_academy, invoice, gateway):
    other = api_for(make_academy(2))
    assert pay(other, invoice).status_code == 404
    assert confirm(other, invoice).status_code == 404
