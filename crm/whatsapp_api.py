"""Calls to the WhatsApp Cloud API. Every academy uses its own number, token and Meta app."""

import hashlib
import hmac
import json
from urllib.parse import urlencode
from urllib.request import Request

from django.conf import settings

from crm import meta

NO_ANSWER = "WhatsApp did not answer. The message may have been sent, so check before repeating it."


def _hmac(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def signature_ok(body: bytes, signature: str, secret: str) -> bool:
    return bool(secret) and hmac.compare_digest(
        f"sha256={_hmac(secret, body)}".encode(), signature.encode()
    )


def _request(
    method: str, path: str, token: str, secret: str, params: dict | None = None, body=None
) -> dict:
    # The proof also makes Meta refuse a wrong app secret, which would otherwise show up only
    # when the first message from a customer could not be checked.
    query = urlencode({**(params or {}), "appsecret_proof": _hmac(secret, token.encode())})
    request = Request(
        f"https://graph.facebook.com/{settings.META_VERSION}{path}?{query}",
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method=method,
    )
    return meta.send(request, f"WhatsApp {method} {path}")


def _call(account, method: str, path: str, params: dict | None = None, body=None) -> dict:
    return _request(method, path, account.access_token, account.app_secret, params, body)


def number(account) -> dict:
    fields = {"fields": "display_phone_number,verified_name"}
    return _call(account, "GET", f"/{account.phone_number_id}", fields)


def templates(account) -> list[dict]:
    found, params = [], {
        "fields": "name,language,category,status,parameter_format,components", "limit": 100,
    }  # fmt: skip
    for _ in range(10):
        page = _call(account, "GET", f"/{account.waba_id}/message_templates", params)
        found += page.get("data", [])
        paging = page.get("paging", {})
        if not paging.get("next"):
            break
        params = {**params, "after": paging["cursors"]["after"]}
    return found


def subscribe(account, callback_url: str) -> None:
    """Ask Meta to send this account's messages to us. A public address is given directly, so
    that academies sharing one Meta app still each get their own."""
    own = {"override_callback_uri": callback_url, "verify_token": account.verify_token}
    body = own if callback_url.startswith("https://") else {}
    _call(account, "POST", f"/{account.waba_id}/subscribed_apps", body=body)


def unsubscribe(account) -> None:
    _call(account, "DELETE", f"/{account.waba_id}/subscribed_apps")


def send_message(account, message: dict) -> str:
    """Returns WhatsApp's own id of the message."""
    body = {"messaging_product": "whatsapp", "recipient_type": "individual", **message}
    return _call(account, "POST", f"/{account.phone_number_id}/messages", body=body)["messages"][0][
        "id"
    ]
