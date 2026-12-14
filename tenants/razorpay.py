"""The only place that talks to Razorpay. Keys and addresses come from the environment."""

import base64
import hashlib
import hmac
import json
import logging
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from django.conf import settings

from common.exceptions import BusinessError

logger = logging.getLogger(__name__)
TIMEOUT = 10


class GatewayError(BusinessError):
    def __init__(self, status: int = 0):
        super().__init__("Could not reach the payment service. Please try again in a minute.")
        self.status = status


def check_ready() -> None:
    needed = ("KEY_ID", "KEY_SECRET", "BASE_URL", "CHECKOUT_URL")
    if not all(getattr(settings, f"RAZOR_{name}") for name in needed):
        raise BusinessError("Online payment is not set up yet. Please contact B Academia.")


def _call(path: str, body: dict | None = None) -> dict:
    """GET, or POST when there is a body."""
    check_ready()
    keys = f"{settings.RAZOR_KEY_ID}:{settings.RAZOR_KEY_SECRET}".encode()
    request = Request(
        settings.RAZOR_BASE_URL + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": "Basic " + base64.b64encode(keys).decode(),
            "Content-Type": "application/json",
        },
    )
    try:
        with urlopen(request, timeout=TIMEOUT) as response:
            return json.load(response)
    except HTTPError as e:
        logger.error("Razorpay %s: %s %s", path, e.code, e.read(500).decode(errors="replace"))
        raise GatewayError(e.code) from None
    except (OSError, ValueError) as e:
        logger.error("Razorpay %s: %s", path, e)
        raise GatewayError from None


def create_order(amount: int, currency: str, receipt: str) -> str:
    """`amount` is in paise."""
    body = {"amount": amount, "currency": currency, "receipt": receipt}
    return _call("/orders", body)["id"]


def captured_payment(order_id: str) -> dict | None:
    """The payment that settled this order, collecting it first if it is only authorised."""
    found = {p["status"]: p for p in _call(f"/orders/{order_id}/payments")["items"]}
    if "captured" in found:
        return found["captured"]
    if payment := found.get("authorized"):
        body = {"amount": payment["amount"], "currency": payment["currency"]}
        return _call(f"/payments/{payment['id']}/capture", body)
    return None


def _signed(message: bytes, secret: str, signature: str) -> bool:
    expected = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return bool(secret) and hmac.compare_digest(expected.encode(), signature.encode())


def checkout_signature_ok(order_id: str, payment_id: str, signature: str) -> bool:
    return _signed(f"{order_id}|{payment_id}".encode(), settings.RAZOR_KEY_SECRET, signature)


def webhook_signature_ok(body: bytes, signature: str) -> bool:
    return _signed(body, settings.RAZOR_WEBHOOK_SECRET, signature)
