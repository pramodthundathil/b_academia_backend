import hashlib
import hmac
import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from crm import meta, whatsapp
from crm.models import Lead, WhatsAppAccount, WhatsAppMessage, WhatsAppTemplate
from notifications.models import Notification

V1 = "/api/v1"
SETUP = {"waba_id": "55501", "phone_number_id": "77701", "access_token": "tok", "app_secret": "sec"}


def template(name="welcome", body="Hi {{1}}, join {{2}}", status="APPROVED", **extra):
    parts = [{"type": "BODY", "text": body}, *extra.pop("parts", [])]
    return {"name": name, "language": "en", "category": "UTILITY", "status": status,
            "parameter_format": "POSITIONAL", "components": parts, **extra}  # fmt: skip


class FakeWhatsApp:
    """Stands in for `crm.whatsapp_api._request`. Templates differ for each account."""

    def __init__(self):
        self.templates = {"55501": [template()]}
        self.sent, self.calls, self.error = [], [], None

    def __call__(self, method, path, token, secret, params=None, body=None):
        self.calls.append((method, path, token, secret, body))
        if self.error is not None:
            raise meta.MetaError(self.error, "Meta said: no")
        if path.endswith("/message_templates"):
            return {"data": self.templates.get(path.split("/")[1], [])}
        if path.endswith("/messages"):
            self.sent.append((path, body))
            return {"messages": [{"id": f"wamid.out{len(self.sent)}"}]}
        if path.endswith("/subscribed_apps"):
            return {"success": True}
        return {"display_phone_number": f"+91 {path[1:]}", "verified_name": "Bright"}


@pytest.fixture
def wa():
    fake = FakeWhatsApp()
    with patch("crm.whatsapp_api._request", fake):
        yield fake


@pytest.fixture
def account(api, wa):
    r = api.put(f"{V1}/crm/whatsapp/", SETUP, format="json")
    assert r.status_code == 200, r.json()
    return WhatsAppAccount.objects.all_tenants().get()


def hook(client, account, number=None, secret="sec", **value):
    value = {"metadata": {"phone_number_id": number or account.phone_number_id}, **value}
    data = {"entry": [{"id": "1", "changes": [{"field": "messages", "value": value}]}]}
    body = json.dumps(data).encode()
    sign = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post(
        f"{V1}/webhooks/whatsapp/{account.token}/", body, content_type="application/json",
        headers={"X-Hub-Signature-256": sign},
    ).status_code  # fmt: skip


def says(text, id="wamid.in1", phone="919876543210", user="IN.1", **extra):
    message = {"id": id, "timestamp": str(int(timezone.now().timestamp())), "type": "text",
               "text": {"body": text}, "from_user_id": user, **extra}  # fmt: skip
    contact = {"profile": {"name": "Asha"}, "user_id": user}
    if phone:
        message["from"] = contact["wa_id"] = phone
    return {"messages": [message], "contacts": [contact]}


@pytest.fixture
def send(api, django_capture_on_commit_callbacks):
    def go(lead_id, body, by=None):
        with django_capture_on_commit_callbacks(execute=True):
            return (by or api).post(f"{V1}/leads/{lead_id}/whatsapp/", body, format="json")

    return go


def add(api, phone="9876543210", **extra):
    body = {"name": "Asha", "phone": phone, "source": "walk_in", **extra}
    return api.post(f"{V1}/leads/", body, format="json").json()


def chat(api, lead_id):
    return api.get(f"{V1}/leads/{lead_id}/whatsapp/").json()["results"]


def leads(api, **params):
    return api.get(f"{V1}/leads/", params).json()["results"]


def template_id(api):
    return api.get(f"{V1}/whatsapp-templates/").json()["results"][0]["id"]


# --- each academy has its own ----------------------------------------------------------
def test_each_academy_has_its_own_number_and_templates(
    api, api_for, make_academy, wa, account, client, send, tenant
):
    other_academy = make_academy(2)
    other = api_for(other_academy)
    assert other.get(f"{V1}/crm/whatsapp/").json() == {"connected": False}
    assert other.get(f"{V1}/whatsapp-templates/").json()["count"] == 0
    taken = other.put(f"{V1}/crm/whatsapp/", SETUP, format="json")
    assert taken.status_code == 409 and "another academy" in taken.json()["error"]["message"]

    wa.templates["55502"] = [template("fees_due", "Fees for {{1}}")]
    mine = {**SETUP, "waba_id": "55502", "phone_number_id": "77702", "access_token": "tok2",
            "app_secret": "sec2"}  # fmt: skip
    assert other.put(f"{V1}/crm/whatsapp/", mine, format="json").status_code == 200
    names = lambda a: [t["name"] for t in a.get(f"{V1}/whatsapp-templates/").json()["results"]]  # noqa: E731
    assert (names(api), names(other)) == (["welcome"], ["fees_due"])

    # A message reaches only the academy it was written to.
    assert hook(client, account, **says("Hello")) == 200
    [lead] = leads(api)
    assert leads(other) == []
    assert other.get(f"{V1}/leads/{lead['id']}/whatsapp/").status_code == 404
    assert send(lead["id"], {"text": "x"}, other).status_code == 404
    assert other.post(f"{V1}/leads/{lead['id']}/whatsapp-read/").status_code == 404
    # Another academy's template cannot be used, and each sends from its own number.
    theirs = add(other)
    body = {"template": template_id(api), "values": ["A", "B"]}
    assert send(theirs["id"], body, other).status_code == 400
    assert send(theirs["id"], {"template": template_id(other), "values": ["A"]}, other)
    assert wa.sent[-1][0] == "/77702/messages" and wa.calls[-1][2:4] == ("tok2", "sec2")
    # Signed by another academy's app, or about another number: nothing happens.
    assert hook(client, account, secret="sec2", **says("x", "wamid.f")) == 403
    assert hook(client, account, number="77702", **says("x", "wamid.g")) == 200
    with tenant(other_academy):
        assert not WhatsAppMessage.objects.filter(is_ours=False).exists()
    assert len(chat(api, lead["id"])) == 1


def test_setting_up(api, api_for, academy, wa, account, settings):
    shown = api.get(f"{V1}/crm/whatsapp/").json()
    assert shown["setup"]["callback_url"].endswith(f"/webhooks/whatsapp/{account.token}/")
    assert not {"access_token", "app_secret"} & set(shown["setup"])  # never shown again
    staff = api_for(academy, "staff")
    assert "setup" not in staff.get(f"{V1}/crm/whatsapp/").json()
    assert staff.put(f"{V1}/crm/whatsapp/", SETUP, format="json").status_code == 403
    # Left empty, the secrets stay. A public address is given to Meta directly.
    settings.SITE_URL = "https://api.example.com"
    again = {"waba_id": "55501", "phone_number_id": "77701", "access_token": "", "app_secret": ""}
    assert api.put(f"{V1}/crm/whatsapp/", again, format="json").status_code == 200
    assert wa.calls[-1][2] == "tok"
    assert wa.calls[-1][4]["override_callback_uri"].startswith("https://api.example.com/")
    wa.error = 190
    assert api.put(f"{V1}/crm/whatsapp/", SETUP, format="json").status_code == 409
    assert api.delete(f"{V1}/crm/whatsapp/").status_code == 204  # even if Meta does not answer
    assert not WhatsAppTemplate.objects.all_tenants().exists()


def test_a_new_account_needs_its_secrets(api, wa):
    body = {"waba_id": "55501", "phone_number_id": "77701"}
    assert api.put(f"{V1}/crm/whatsapp/", body, format="json").status_code == 409
    body = {**SETUP, "phone_number_id": "+91 98765"}
    assert api.put(f"{V1}/crm/whatsapp/", body, format="json").status_code == 400
    assert not WhatsAppAccount.objects.all_tenants().exists()


def test_meta_checks_the_address(client, account):
    url = f"{V1}/webhooks/whatsapp/{account.token}/"
    ask = {"hub.challenge": "42", "hub.verify_token": account.verify_token}
    assert client.get(url, ask).content == b"42"
    assert client.get(url, {**ask, "hub.verify_token": "x"}).status_code == 403
    assert client.get(f"{V1}/webhooks/whatsapp/wrong/", ask).status_code == 404


# --- messages from customers ---------------------------------------------------------------
def test_a_stranger_becomes_a_lead_once(api, account, client, tenant, academy):
    for _ in range(2):
        assert hook(client, account, **says("Fees?")) == 200
    hook(client, account, **says("Anyone?", "wamid.in2"))
    [lead] = leads(api, chats=1)
    assert (lead["name"], lead["phone"], lead["source"]) == ("Asha", "+919876543210", "whatsapp")
    assert lead["wa_unread"] and lead["whatsapp_open_until"] and lead["last_message"] == "Anyone?"
    assert [m["text"] for m in chat(api, lead["id"])] == ["Anyone?", "Fees?"]
    with tenant(academy):
        assert Notification.objects.count() == 1  # not one for each line
    assert api.get(f"{V1}/leads/summary/").json()["unread"] == 1
    api.post(f"{V1}/leads/{lead['id']}/whatsapp-read/")
    assert not leads(api)[0]["wa_unread"]


def test_someone_known_is_recognised(api, account, client, tenant, academy):
    lead = add(api)  # typed without a country code
    hook(client, account, **says("Hi"))
    assert [x["id"] for x in leads(api)] == [lead["id"]]
    # Later they hide their number: WhatsApp's own id still tells who it is.
    hook(client, account, **says("Me again", "wamid.in2", phone=""))
    assert len(chat(api, lead["id"])) == 2
    # After joining they are still the same person, not a new lead.
    won = next(s for s in api.get(f"{V1}/lead-stages/").json()["results"] if s["kind"] == "won")
    api.post(f"{V1}/leads/{lead['id']}/move/", {"stage": won["id"]}, format="json")
    hook(client, account, **says("Timetable?", "wamid.in3"))
    assert len(leads(api)) == 1 and len(chat(api, lead["id"])) == 3


def test_someone_without_a_number_can_be_answered(api, account, client, wa, send):
    hook(client, account, **says("Hi", phone=""))
    [lead] = leads(api)
    assert lead["phone"] == ""
    url = f"{V1}/leads/{lead['id']}/"
    assert api.patch(url, {"name": "Asha K", "phone": ""}, format="json").status_code == 200
    assert send(lead["id"], {"text": "Hello"}).status_code == 201
    assert wa.sent[0][1]["recipient"] == "IN.1" and "to" not in wa.sent[0][1]


@pytest.mark.parametrize(
    ("message", "words"),
    [
        ({"type": "image", "image": {"caption": "My marks"}}, "[Picture] My marks"),
        ({"type": "button", "button": {"text": "Yes"}}, "Yes"),
        ({"type": "interactive", "interactive": {"list_reply": {"title": "Piano"}}}, "Piano"),
        ({"type": "reaction", "reaction": {"emoji": "👍"}}, "Reacted 👍"),
        ({"type": "unsupported", "errors": []}, "[A message that cannot be shown here"),
    ],
)
def test_other_kinds_of_message(message, words):
    assert whatsapp.words_of(message).startswith(words)


def test_broken_messages(client, account):
    assert hook(client, account, messages=[{"type": "text"}]) == 400
    assert hook(client, account, messages=[{"id": "1", "type": "text"}]) == 200  # from nobody


# --- messages to customers --------------------------------------------------------------------
def test_free_text_only_within_a_day(api, account, client, wa, send, tenant, academy):
    lead = add(api)
    r = send(lead["id"], {"text": "Hello"})
    assert r.status_code == 409 and "template" in r.json()["error"]["message"]
    hook(client, account, **says("Hi"))
    assert send(lead["id"], {"text": "Hello"}).status_code == 201
    path, body = wa.sent[0]
    assert (path, body["to"], body["text"]["body"]) == ("/77701/messages", "919876543210", "Hello")
    assert chat(api, lead["id"])[0]["status"] == "sent"
    with tenant(academy):
        Lead.objects.update(wa_inbound_at=timezone.now() - timedelta(hours=25))
    assert send(lead["id"], {"text": "Hello"}).status_code == 409


def test_a_changed_number_has_not_written(api, account, client, send):
    lead = add(api)
    hook(client, account, **says("Hi"))
    api.patch(f"{V1}/leads/{lead['id']}/", {"phone": "9000000001"}, format="json")
    assert send(lead["id"], {"text": "Hello"}).status_code == 409


def test_sending_a_template(api, account, wa, send):
    lead, t = add(api), template_id(api)
    for values in ([], ["Asha"], ["Asha", " "]):
        assert send(lead["id"], {"template": t, "values": values}).status_code in (400, 409)
    r = send(lead["id"], {"template": t, "values": ["Asha", "Piano\nclass"]})
    assert r.status_code == 201 and r.json()["text"] == "Hi Asha, join Piano class"
    assert wa.sent[0][1]["template"] == {
        "name": "welcome", "language": {"code": "en"},
        "components": [{"type": "body", "parameters": [
            {"type": "text", "text": "Asha"}, {"type": "text", "text": "Piano class"}]}],
    }  # fmt: skip
    assert send(lead["id"], {}).status_code == 400
    assert send(lead["id"], {"template": t, "text": "x"}).status_code == 400


def test_named_blanks_and_templates_that_cannot_be_sent(api, account, wa, send):
    wa.templates["55501"] = [
        template("a_named", "Hi {{name}}", parameter_format="NAMED",
                 parts=[{"type": "HEADER", "format": "TEXT", "text": "For {{name}}"}]),
        template("b_wait", "Hi", status="PENDING"),
        template("c_picture", "Hi", parts=[{"type": "HEADER", "format": "IMAGE"}]),
        template("d_link", "Hi", parts=[{"type": "BUTTONS", "buttons": [
            {"type": "URL", "url": "https://x.test/{{1}}"}]}]),
    ]  # fmt: skip
    assert api.post(f"{V1}/whatsapp-templates/sync/").json() == {"found": 4}
    rows = {t["name"]: t for t in api.get(f"{V1}/whatsapp-templates/").json()["results"]}
    assert "welcome" not in rows  # no longer at WhatsApp
    can = api.get(f"{V1}/whatsapp-templates/", {"sendable": 1}).json()["results"]
    assert [t["name"] for t in can] == ["a_named"]
    lead = add(api)
    for name in ("b_wait", "c_picture", "d_link"):
        assert send(lead["id"], {"template": rows[name]["id"]}).status_code == 409
    wanted = [v["where"] for v in rows["a_named"]["variables"]]
    values = ["Asha" if w == "body" else "Parents" for w in wanted]
    r = send(lead["id"], {"template": rows["a_named"]["id"], "values": values})
    assert r.json()["text"] == "For Parents\n\nHi Asha"
    [header, body] = wa.sent[0][1]["template"]["components"]
    assert body["parameters"] == [{"type": "text", "text": "Asha", "parameter_name": "name"}]


def test_statuses_never_go_backwards(api, account, client, send):
    lead = add(api)
    send(lead["id"], {"template": template_id(api), "values": ["A", "B"]})
    ours = WhatsAppMessage.objects.all_tenants().get()
    now = lambda: chat(api, lead["id"])[0]  # noqa: E731
    hook(client, account, statuses=[{"id": ours.wa_id, "status": "read"}])
    hook(client, account, statuses=[{"id": ours.wa_id, "status": "delivered"}])
    assert now()["status"] == "read"
    # A status may overtake the answer to our own request, so our id counts too.
    WhatsAppMessage.objects.all_tenants().update(status="sending", wa_id="")
    failed = {"id": "wamid.x", "status": "failed", "biz_opaque_callback_data": str(ours.public_id),
              "errors": [{"title": "T", "error_data": {"details": "Not on WhatsApp"}}]}  # fmt: skip
    hook(client, account, statuses=[failed])
    assert (now()["status"], now()["error"]) == ("failed", "Not on WhatsApp")


def test_problems_are_shown(api, account, wa, send):
    lead, t = add(api), template_id(api)
    for code, words in ((190, "Meta said"), (0, "may have been sent")):
        wa.error = code
        send(lead["id"], {"template": t, "values": ["A", "B"]})
        assert words in chat(api, lead["id"])[0]["error"]
    assert "new one" in api.get(f"{V1}/crm/whatsapp/").json()["problem"]


def test_lost_messages_are_sent_but_never_twice(api, account, wa, tenant, academy):
    lead = add(api)
    body = {"template": template_id(api), "values": ["A", "B"]}
    for _ in range(2):  # without the task that follows
        api.post(f"{V1}/leads/{lead['id']}/whatsapp/", body, format="json")
    rows = WhatsAppMessage.objects.all_tenants()
    old = timezone.now() - timedelta(minutes=15)
    rows.update(created_at=old, updated_at=old)
    rows.filter(pk=rows.first().pk).update(status="sending")
    assert whatsapp.deliver_waiting() == 1
    assert whatsapp.deliver_waiting() == 0
    assert len(wa.sent) == 1
    assert sorted(rows.values_list("status", flat=True)) == ["failed", "sent"]


def test_who_may_send(api, api_for, academy, account, send):
    lead = add(api)
    trainer = api_for(academy, "trainer")
    assert trainer.get(f"{V1}/leads/{lead['id']}/whatsapp/").status_code == 403
    assert send(lead["id"], {"text": "x"}, trainer).status_code == 403


def test_a_foreign_academy_needs_country_codes(api, academy, account, send):
    academy.country = "UAE"
    academy.save()
    t = {"template": template_id(api), "values": ["A", "B"]}
    assert send(add(api)["id"], t).status_code == 409
    assert send(add(api, "+971501234567")["id"], t).status_code == 201


def test_lists_take_the_same_queries_however_long(api, account, client, send):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    def queries(url):
        with CaptureQueriesContext(connection) as seen:
            assert api.get(url).status_code == 200
        return len(seen)

    hook(client, account, **says("Hi"))
    [lead] = leads(api)
    send(lead["id"], {"text": "One"})
    urls = [f"{V1}/leads/?chats=1&ordering=-chat", f"{V1}/leads/{lead['id']}/whatsapp/"]
    [queries(u) for u in urls]  # what is kept after the first time
    before = [queries(u) for u in urls]
    for n in range(4):
        hook(client, account, **says("Hi", f"wamid.m{n}", f"91900000000{n}", f"IN.m{n}"))
        send(lead["id"], {"text": f"More {n}"})
    assert len(leads(api, chats=1)) == 5 and len(chat(api, lead["id"])) == 6
    assert [queries(u) for u in urls] == before
