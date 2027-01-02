import hashlib
import hmac
import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest

from crm import meta, meta_leads
from crm.models import Integration, MetaLead

HOOK = "/api/v1/webhooks/meta/"


class FakeMeta:
    """Stands in for `crm.meta._request`."""

    def __init__(self):
        self.pages = [{"id": "111", "name": "Bright Page", "access_token": "page-token"}]
        self.leads, self.calls, self.error = {}, [], None

    def __call__(self, method, path, params):
        self.calls.append((method, path, params))
        if self.error:
            raise meta.MetaError(self.error, "Facebook said: no")
        if path == "/oauth/access_token":
            return {"access_token": "long" if "fb_exchange_token" in params else "short"}
        if path == "/me/accounts":
            assert params["access_token"] == "long"
            return {"data": self.pages}
        if path.endswith("/subscribed_apps"):
            return {"success": True}
        return self.leads[path[1:]]


@pytest.fixture
def fb():
    fake = FakeMeta()
    with patch("crm.meta._request", fake):
        yield fake


def connect(api):
    url = api.post("/api/v1/crm/meta/").json()["url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    body = {"code": "c", "state": state}
    return api.post("/api/v1/crm/meta/finish/", body, format="json")


@pytest.fixture
def page(api, fb):
    r = connect(api)
    assert r.status_code == 200, r.json()
    return api.get("/api/v1/lead-integrations/").json()["results"][0]


def answer(platform="fb", **fields):
    data = [{"name": k, "values": [v]} for k, v in fields.items()]
    return {"id": "1", "field_data": data, "platform": platform}


@pytest.fixture
def tell(client, django_capture_on_commit_callbacks):
    def send(*ids, page="111", secret="meta_secret"):
        value = [{"field": "leadgen", "value": {"leadgen_id": i, "page_id": page}} for i in ids]
        body = json.dumps({"object": "page", "entry": [{"id": page, "changes": value}]}).encode()
        sign = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        with django_capture_on_commit_callbacks(execute=True):
            return client.post(
                HOOK, body, content_type="application/json", headers={"X-Hub-Signature-256": sign}
            ).status_code

    return send


def leads(api):
    return api.get("/api/v1/leads/").json()["results"]


def test_connecting_a_page(api, fb, page):
    assert (page["name"], page["page_id"], page["path"]) == ("Bright Page", "111", "")
    assert "page-token" not in json.dumps(page)
    assert ("POST", "/111/subscribed_apps") in [c[:2] for c in fb.calls]
    assert connect(api).status_code == 200  # again: the same one, not a second
    assert api.get("/api/v1/lead-integrations/").json()["count"] == 1


def test_an_answer_belongs_to_who_started(api, api_for, academy, fb):
    url = api.post("/api/v1/crm/meta/").json()["url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    someone = api_for(academy, "academy_admin")
    for client, sent in ((someone, state), (api, "made-up")):
        body = {"code": "c", "state": sent}
        r = client.post("/api/v1/crm/meta/finish/", body, format="json")
        assert r.status_code == 409
    assert not fb.calls
    assert api_for(academy, "staff").post("/api/v1/crm/meta/").status_code == 403


def test_a_page_serves_one_academy(api, page, api_for, make_academy, fb, tell, tenant):
    other_academy = make_academy(2)
    other = api_for(other_academy)
    r = connect(other)
    assert r.status_code == 409 and "another academy" in r.json()["error"]["message"]
    fb.leads["5"] = answer(full_name="Asha", phone_number="+919876543210")
    assert tell("5") == 200
    assert len(leads(api)) == 1 and leads(other) == []
    with tenant(other_academy):
        assert not Integration.objects.exists() and not MetaLead.objects.exists()


def test_a_lead_arrives_once_with_its_answers(api, page, fb, tell):
    fb.leads["5"] = answer(
        "ig", full_name="Asha", phone_number="+919876543210", email="asha@example.com",
        which_batch="Evening",
    )  # fmt: skip
    assert tell("5") == tell("5") == 200
    [lead] = leads(api)
    assert (lead["name"], lead["source"]) == ("Asha", "instagram")
    history = api.get(f"/api/v1/leads/{lead['id']}/activity/").json()["results"]
    assert len(history) == 1 and "Which batch: Evening" in history[0]["text"]


def test_meta_test_leads_are_kept_too(api, page, fb, tell):
    dummy = "<test lead: dummy data for {}>"
    fb.leads["6"] = answer(
        full_name=dummy.format("full_name"), phone_number=dummy.format("phone_number"),
        email="test@fb.com",
    )  # fmt: skip
    assert tell("6") == 200
    [lead] = leads(api)
    assert lead["email"] == "test@fb.com" and lead["phone"] == ""


def test_nothing_is_lost_while_access_is_gone(api, page, fb, tell):
    fb.leads["7"] = answer(full_name="Asha", email="a@example.com")
    fb.error = meta.EXPIRED
    assert tell("7") == 200
    item = api.get("/api/v1/lead-integrations/").json()["results"][0]
    assert leads(api) == [] and "Connect Facebook again" in item["problem"]
    assert meta_leads.fetch_waiting() == 0  # not yet time to try again
    fb.error = None
    assert connect(api).status_code == 200
    assert meta_leads.fetch_waiting() == 1
    assert len(leads(api)) == 1
    assert api.get("/api/v1/lead-integrations/").json()["results"][0]["problem"] == ""


def test_a_suspended_academys_leads_wait(api, academy, page, fb, tell):
    fb.leads["8"] = answer(full_name="Asha", email="a@example.com")
    academy.status = "suspended"
    academy.save()
    assert tell("8") == 200
    assert leads(api) == []
    academy.status = "active"
    academy.save()
    assert meta_leads.fetch_waiting() == 1


def test_forged_unknown_and_broken_messages(api, client, page, fb, tell):
    assert tell("9", secret="wrong") == 403
    assert tell("9", page="999") == 200  # a Page nobody here has
    assert not MetaLead.objects.all_tenants().exists()
    for body in (b"[]", b"nonsense", b'{"entry": [{"changes": [{"field": "leadgen"}]}]}'):
        sign = "sha256=" + hmac.new(b"meta_secret", body, hashlib.sha256).hexdigest()
        r = client.post(
            HOOK, body, content_type="application/json", headers={"X-Hub-Signature-256": sign}
        )
        assert r.status_code == 400


def test_meta_checks_our_address(client, settings):
    ask = {"hub.mode": "subscribe", "hub.challenge": "42", "hub.verify_token": "verify_me"}
    r = client.get(HOOK, ask)
    assert (r.status_code, r.content) == (200, b"42") and r["Content-Type"] == "text/plain"
    assert client.get(HOOK, {**ask, "hub.verify_token": "no"}).status_code == 403
    settings.META_APP_SECRET = ""
    assert client.get(HOOK, ask).status_code == 404
    assert client.post(HOOK, b"{}", content_type="application/json").status_code == 404


def test_switching_off_and_disconnecting(api, page, fb, tell, client):
    url = f"/api/v1/lead-integrations/{page['id']}/"
    token = Integration.objects.all_tenants().get().token
    body = {"name": "A", "phone": "9000000001"}
    assert client.post(f"/api/v1/webhooks/leads/{token}/", body).status_code == 404
    assert api.post(f"{url}renew/").status_code == 409
    api.patch(url, {"is_active": False}, format="json")
    tell("10")
    assert not MetaLead.objects.all_tenants().exists()
    fb.error = 1  # Facebook is not answering: it is removed here all the same
    assert api.delete(url).status_code == 204
    assert fb.calls[-1][:2] == ("DELETE", "/111/subscribed_apps")
    assert api.get("/api/v1/lead-integrations/").json()["count"] == 0


def test_not_set_up(api, settings):
    settings.META_APP_ID = ""
    assert api.get("/api/v1/crm/meta/").json() == {"ready": False}
    assert api.post("/api/v1/crm/meta/").status_code == 409


def test_one_bad_lead_does_not_hold_up_the_rest(api, page, fb, tell):
    fb.leads["21"] = {"field_data": "nonsense"}
    fb.leads["22"] = answer(full_name="Asha", email="a@example.com")
    assert tell("21", "22") == 200
    assert [x["name"] for x in leads(api)] == ["Asha"]
    assert MetaLead.objects.all_tenants().get(lead_id="21").attempts == 1
