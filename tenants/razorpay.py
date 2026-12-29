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
    def __init__(self, status: int = 0, message: str | None = None):
        super().__init__(
            message or "Could not reach the payment service. Please try again in a minute."
        )
        self.status = status


def check_ready(key_id: str | None = None, key_secret: str | None = None) -> None:
    kid = settings.RAZOR_KEY_ID if key_id is None else key_id
    secret = settings.RAZOR_KEY_SECRET if key_secret is None else key_secret
    if not all((kid, secret, settings.RAZOR_BASE_URL, settings.RAZOR_CHECKOUT_URL)):
        raise BusinessError("Online payment is not set up yet. Please contact B Academia.")


def _request(path: str, body: dict | None, key_id: str, key_secret: str) -> dict:
    """GET, or POST when there is a body."""
    check_ready(key_id, key_secret)
    keys = f"{key_id}:{key_secret}".encode()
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
        if e.code == 401:
            raise GatewayError(
                401, "Razorpay authentication failed. Check your Razorpay Key ID and Key Secret."
            ) from None
        raise GatewayError(e.code) from None
    except (OSError, ValueError) as e:
        logger.error("Razorpay %s: %s", path, e)
        raise GatewayError from None


def _call(path: str, body: dict | None = None) -> dict:
    return _request(path, body, settings.RAZOR_KEY_ID, settings.RAZOR_KEY_SECRET)


def _send(path: str, body: dict | None = None, *, auth: tuple[str, str] | None = None) -> dict:
    if auth is None:
        return _call(path, body)
    return _request(path, body, auth[0], auth[1])


def create_order(
    amount: int, currency: str, receipt: str, *, auth: tuple[str, str] | None = None
) -> str:
    """`amount` is in paise."""
    body = {"amount": amount, "currency": currency, "receipt": receipt}
    return _send("/orders", body, auth=auth)["id"]


def captured_payment(order_id: str, *, auth: tuple[str, str] | None = None) -> dict | None:
    """The payment that settled this order, collecting it first if it is only authorised."""
    found = {p["status"]: p for p in _send(f"/orders/{order_id}/payments", auth=auth)["items"]}
    if "captured" in found:
        return found["captured"]
    if payment := found.get("authorized"):
        body = {"amount": payment["amount"], "currency": payment["currency"]}
        return _send(f"/payments/{payment['id']}/capture", body, auth=auth)
    return None


def _signed(message: bytes, secret: str, signature: str) -> bool:
    expected = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return bool(secret) and hmac.compare_digest(expected.encode(), signature.encode())


def checkout_signature_ok(
    order_id: str, payment_id: str, signature: str, *, key_secret: str | None = None
) -> bool:
    secret = settings.RAZOR_KEY_SECRET if key_secret is None else key_secret
    return _signed(f"{order_id}|{payment_id}".encode(), secret, signature)


def webhook_signature_ok(body: bytes, signature: str, *, webhook_secret: str | None = None) -> bool:
    secret = settings.RAZOR_WEBHOOK_SECRET if webhook_secret is None else webhook_secret
    return _signed(body, secret, signature)
