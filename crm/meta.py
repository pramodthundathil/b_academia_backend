"""The only place that talks to Meta (Facebook and Instagram). One Meta app serves every academy;
each academy allows it to read the leads of its own Pages."""

import hashlib
import hmac
import json
import logging
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.conf import settings

from common.exceptions import BusinessError

logger = logging.getLogger(__name__)
TIMEOUT = 10
SCOPES = [
    "pages_show_list", "pages_read_engagement", "pages_manage_metadata", "pages_manage_ads",
    "leads_retrieval", "ads_management",
]  # fmt: skip
EXPIRED, BAD_FIELD = 190, 100  # Meta's own error codes


class MetaError(BusinessError):
    def __init__(self, code: int = 0, message: str = ""):
        super().__init__(message or "Could not reach Meta. Please try again in a minute.")
        self.code = code


def is_ready() -> bool:
    return all((settings.META_APP_ID, settings.META_APP_SECRET, settings.META_VERIFY_TOKEN))


def redirect_uri() -> str:
    return f"{settings.WEB_URL}/crm/meta"


def sign_in_url(state: str) -> str:
    query = {
        "client_id": settings.META_APP_ID,
        "redirect_uri": redirect_uri(),
        "state": state,
        "scope": ",".join(SCOPES),
        "auth_type": "rerequest",  # asks again for what was refused before
    }
    return f"https://www.facebook.com/{settings.META_VERSION}/dialog/oauth?{urlencode(query)}"


def _hmac(message: bytes) -> str:
    return hmac.new(settings.META_APP_SECRET.encode(), message, hashlib.sha256).hexdigest()


def signature_ok(body: bytes, signature: str) -> bool:
    expected = f"sha256={_hmac(body)}"
    return bool(settings.META_APP_SECRET) and hmac.compare_digest(
        expected.encode(), signature.encode()
    )


def _request(method: str, path: str, params: dict) -> dict:
    """The address holds secrets, so it is never logged."""
    url, body = f"https://graph.facebook.com/{settings.META_VERSION}{path}", urlencode(params)
    request = (
        Request(url, data=body.encode(), method=method)
        if method == "POST"
        else Request(f"{url}?{body}", method=method)
    )
    return send(request, f"Meta {method} {path}")


def send(request: Request, label: str) -> dict:
    """`label` is what the log says instead of the address."""
    try:
        with urlopen(request, timeout=TIMEOUT) as response:
            return json.load(response)
    except HTTPError as e:
        try:
            error = json.loads(e.read(5000))["error"]
            details = (error.get("error_data") or {}).get("details")
            code, text = int(error.get("code", 0)), str(details or error.get("message", ""))[:250]
        except (KeyError, TypeError, ValueError, AttributeError, OSError):
            code, text = 0, ""
        logger.error("%s: %s, code %s: %s", label, e.code, code, text)
        raise MetaError(code or e.code, f"Meta said: {text}" if text else "") from None
    except (OSError, ValueError) as e:
        logger.error("%s: %s", label, type(e).__name__)
        raise MetaError from None


def _as(token: str, **params) -> dict:
    return {**params, "access_token": token, "appsecret_proof": _hmac(token.encode())}


def user_token(code: str) -> str:
    """Swap the code from the sign-in for a token that lasts. Page tokens made with a lasting one
    have no end date."""
    app = {"client_id": settings.META_APP_ID, "client_secret": settings.META_APP_SECRET}
    path = "/oauth/access_token"
    short = _request("GET", path, {**app, "redirect_uri": redirect_uri(), "code": code})
    swap = {"grant_type": "fb_exchange_token", "fb_exchange_token": short["access_token"]}
    return _request("GET", path, {**app, **swap})["access_token"]


def pages(token: str) -> list[dict]:
    """The Pages this person allowed: id, name and access_token of each."""
    found = _request("GET", "/me/accounts", _as(token, fields="id,name,access_token", limit=100))
    return [p for p in found.get("data", []) if p.get("access_token")]


def subscribe(page_id: str, token: str) -> None:
    """Ask Meta to tell us about new leads of this Page."""
    _request("POST", f"/{page_id}/subscribed_apps", _as(token, subscribed_fields="leadgen"))


def unsubscribe(page_id: str, token: str) -> None:
    _request("DELETE", f"/{page_id}/subscribed_apps", _as(token))


def lead(leadgen_id: str, token: str) -> dict:
    path = f"/{leadgen_id}"
    try:
        fields = "id,field_data,platform,campaign_name"
        return _request("GET", path, _as(token, fields=fields))
    except MetaError as e:
        if e.code != BAD_FIELD:
            raise
        return _request("GET", path, _as(token))  # the answers matter more than the extras


def new_leads(body: bytes) -> list[tuple[str, str]]:
    """(page id, lead id) of each new lead in a message from Meta."""
    found = []
    for entry in json.loads(body).get("entry", []):
        for change in entry.get("changes", []):
            if change.get("field") == "leadgen":
                value = change["value"]
                page, lead_id = str(value["page_id"]), str(value["leadgen_id"])
                if page.isdigit() and lead_id.isdigit() and len(lead_id) <= 40:
                    found.append((page, lead_id))
    return found
