from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from api.views.crm import EnquiryThrottle
from crm import services
from crm.models import Activity, FollowUp, Integration, Lead, Stage
from notifications.models import Notification
from rbac.models import Membership, Permission, Role

BASE = "/api/v1"


def post(api, url, body=None):
    return api.post(f"{BASE}/{url}/", body or {}, format="json")


def patch(api, url, body):
    return api.patch(f"{BASE}/{url}/", body, format="json")


def get(api, url, **params):
    return api.get(f"{BASE}/{url}/", params)


def add(api, name="Asha", phone="9876543210", **extra):
    r = post(api, "leads", {"name": name, "phone": phone, "source": "walk_in", **extra})
    assert r.status_code == 201, r.json()
    return r.json()


def later(**kwargs):
    return (timezone.now() + timedelta(**(kwargs or {"days": 1}))).isoformat()


def stage_id(api, name):
    return next(s["id"] for s in get(api, "lead-stages").json()["results"] if s["name"] == name)


@pytest.fixture
def make_caller(api_for, make_member, tenant):
    """Someone who sees only the leads given to them."""

    def make(academy, *codes):
        codes = codes or ("lead.view", "lead.create", "lead.update")
        with tenant(academy):
            role, _ = Role.objects.get_or_create(
                academy=academy, name=" ".join(codes), base_type="custom"
            )
            role.permissions.set(Permission.objects.filter(codename__in=codes))
        return api_for(academy, make_member(academy, "custom", role=role))

    return make


@pytest.fixture
def address(api):
    r = post(api, "lead-integrations", {"name": "Our website", "source": "website"})
    assert r.status_code == 201, r.json()
    return r.json()["path"]


# --- one academy never sees another --------------------------------------------------
def test_academies_are_separate(api, api_for, make_academy, address, tenant, academy):
    lead = add(api)
    integration = get(api, "lead-integrations").json()["results"][0]["id"]
    stage = stage_id(api, "Contacted")
    post(api, f"leads/{lead['id']}/call", {"status": "connected"})
    other_academy = make_academy(2)
    other = api_for(other_academy)

    for url in ("leads", "calls", "lead-integrations"):
        assert get(other, url).json()["count"] == 0
    assert get(other, "leads/summary").json()["total"] == 0
    assert get(other, "crm/dashboard").json()["numbers"]["open"] == 0
    assert str(api.member.public_id) not in get(other, "lead-agents").content.decode()
    assert stage not in get(other, "lead-stages").content.decode()

    assert get(other, f"leads/{lead['id']}").status_code == 404
    assert get(other, f"leads/{lead['id']}/activity").status_code == 404
    assert patch(other, f"leads/{lead['id']}", {"name": "X"}).status_code == 404
    assert other.delete(f"{BASE}/leads/{lead['id']}/").status_code == 404
    for action, body in {
        "call": {"status": "busy"}, "note": {"note": "x"}, "follow-up": {"at": later()},
        "assign": {"to": None}, "convert": {}, "move": {"stage": stage_id(other, "Contacted")},
    }.items():  # fmt: skip
        assert post(other, f"leads/{lead['id']}/{action}", body).status_code == 404, action
    for url in ("follow-ups", "overview"):
        assert get(other, f"leads/{lead['id']}/{url}").status_code == 404
    assert post(other, f"leads/{lead['id']}/follow-up/done").status_code == 404
    for url in (f"lead-stages/{stage}", f"lead-integrations/{integration}"):
        assert patch(other, url, {"name": "X"}).status_code == 404
        assert other.delete(f"{BASE}/{url}/").status_code == 404

    # Nor can anything of ours be attached to theirs.
    theirs = add(other)
    assert post(other, f"leads/{theirs['id']}/move", {"stage": stage}).status_code == 400
    to = {"to": str(api.member.public_id)}
    assert post(other, f"leads/{theirs['id']}/assign", to).status_code == 400
    body = {"name": "B", "phone": "9000000001", "source": "other", "assigned_to": to["to"]}
    assert post(other, "leads", body).status_code == 400
    body = {"name": "Site", "source": "website", "assign_to": to["to"]}
    assert post(other, "lead-integrations", body).status_code == 400
    with tenant(academy):
        assert Lead.objects.get().name == "Asha"


def test_an_enquiry_reaches_only_its_own_academy(api, api_for, make_academy, address):
    other = api_for(make_academy(2))
    add(other)  # the same person, known to another academy
    body = {"name": "Asha", "phone": "+91 98765 43210"}
    assert post(APIClient(), address[8:-1], body).status_code == 201
    assert get(api, "leads").json()["count"] == 1
    theirs = get(other, "leads").json()["results"]
    assert len(theirs) == 1
    assert get(other, f"leads/{theirs[0]['id']}/activity").json()["count"] == 1


# --- who may do what --------------------------------------------------------------------
def test_students_and_trainers_have_no_crm(api_for, academy):
    for kind in ("student", "trainer"):
        client = api_for(academy, kind)
        for url in ("leads", "calls", "crm/dashboard", "lead-stages", "lead-agents"):
            assert get(client, url).status_code == 403


def test_callers_see_only_their_own_leads(api, make_caller, academy):
    caller = make_caller(academy)
    lead = add(api)
    post(api, f"leads/{lead['id']}/call", {"status": "busy"})
    assert get(caller, "leads").json()["count"] == get(caller, "calls").json()["count"] == 0
    assert get(caller, f"leads/{lead['id']}").status_code == 404
    assert get(caller, "crm/dashboard").json()["numbers"]["calls_today"] == 0
    r = post(api, f"leads/{lead['id']}/assign", {"to": str(caller.member.public_id)})
    assert r.json()["assigned_to"] == caller.member.user.full_name
    assert get(caller, "leads").json()["count"] == get(caller, "calls").json()["count"] == 1
    # What they add is theirs; they cannot give it to someone else.
    mine = add(caller, "Binu", "9000000002", assigned_to=str(api.member.public_id))
    assert mine["assigned_to_id"] == str(caller.member.public_id)
    url = f"leads/{mine['id']}"
    assert post(caller, f"{url}/assign", {"to": None}).status_code == 403
    assert caller.delete(f"{BASE}/{url}/").status_code == 403
    assert get(caller, "lead-integrations").status_code == 403
    assert post(caller, "lead-stages", {"name": "X"}).status_code == 403


def test_staff_work_leads_but_do_not_manage(api_for, academy):
    staff = api_for(academy, "staff")
    lead = add(staff)
    assert lead["assigned_to"] == ""
    assert staff.delete(f"{BASE}/leads/{lead['id']}/").status_code == 403
    assert get(staff, "lead-integrations").status_code == 403


def test_a_lead_goes_only_to_someone_who_can_open_it(api, api_for, academy):
    trainer = api_for(academy, "trainer")
    lead = add(api)
    r = post(api, f"leads/{lead['id']}/assign", {"to": str(trainer.member.public_id)})
    assert r.status_code == 409
    agents = get(api, "lead-agents").json()["results"]
    assert str(trainer.member.public_id) not in [a["id"] for a in agents]


def test_a_suspended_academy_can_only_look(api, academy, address):
    lead = add(api)
    academy.status = "suspended"
    academy.save()
    assert get(api, "leads").status_code == 200
    assert post(api, f"leads/{lead['id']}/call", {"status": "busy"}).status_code == 403
    body = {"name": "A", "phone": "9000000001"}
    assert post(APIClient(), address[8:-1], body).status_code == 403


# --- leads --------------------------------------------------------------------------------
def test_a_lead_needs_a_way_to_reach_them(api):
    r = post(api, "leads", {"name": "A", "source": "other"})
    assert r.status_code == 400 and "phone" in r.json()["error"]["details"]
    r = post(api, "leads", {"name": "A", "phone": "abc", "source": "other"})
    assert r.status_code == 400
    lead = add(api)
    assert patch(api, f"leads/{lead['id']}", {"phone": ""}).status_code == 409


def test_the_same_person_is_not_added_twice(api):
    lead = add(api, email="Asha@Example.com")
    for person in ({"phone": "+91 98765-43210"}, {"email": "asha@example.com"}):
        r = post(api, "leads", {"name": "B", "source": "other", **person})
        assert r.status_code == 409
    # Once closed, they can come back as a new lead.
    lost = {"stage": stage_id(api, "Lost"), "reason": "Fees"}
    assert post(api, f"leads/{lead['id']}/move", lost).status_code == 200
    add(api)
    back = {"stage": stage_id(api, "New")}
    assert post(api, f"leads/{lead['id']}/move", back).status_code == 409


def test_moving_through_the_stages(api):
    lead = add(api)
    url = f"leads/{lead['id']}"
    assert lead["stage"] == "New"
    post(api, f"{url}/follow-up", {"at": later()})
    assert post(api, f"{url}/move", {"stage": stage_id(api, "Interested")}).status_code == 200
    lost = {"stage": stage_id(api, "Lost")}
    assert post(api, f"{url}/move", lost).status_code == 409  # a reason is needed
    r = post(api, f"{url}/move", {**lost, "reason": "Too far"}).json()
    assert r["lost_reason"] == "Too far" and r["next_follow_up_at"] is None
    assert post(api, f"{url}/follow-up", {"at": later()}).status_code == 409
    kinds = [a["kind"] for a in get(api, f"{url}/activity").json()["results"]]
    assert kinds == ["stage", "stage", "follow_up", "created"]
    assert post(api, f"{url}/move", {"stage": stage_id(api, "New")}).json()["lost_reason"] == ""


def test_calls_settle_and_plan_follow_ups(api):
    lead = add(api)
    url = f"leads/{lead['id']}"
    assert post(api, f"{url}/call", {"status": "call_back"}).status_code == 409
    at = later(hours=3)
    r = post(api, f"{url}/call", {"status": "call_back", "next_follow_up_at": at})
    assert r.status_code == 201 and r.json()["last_call_status"] == "call_back"
    assert r.json()["next_follow_up_at"]
    past = {"status": "busy", "next_follow_up_at": later(days=-1)}
    assert post(api, f"{url}/call", past).status_code == 409
    body = {"status": "connected", "duration_minutes": 4, "note": "Wants evenings"}
    assert post(api, f"{url}/call", body).json()["next_follow_up_at"] is None
    calls = get(api, "calls", status="connected").json()["results"]
    assert [(c["lead"], c["duration_minutes"]) for c in calls] == [("Asha", 4)]
    assert get(api, "calls/summary").json() == {
        "total": 2, "today": 2, "connected": 1, "call_back": 1, "not_reached": 0,
    }  # fmt: skip
    assert post(api, f"{url}/call", {"status": "nonsense"}).status_code == 400


def test_list_filters_and_numbers_agree(api, tenant, academy):
    for n in range(3):
        add(api, f"Lead {n}", f"900000000{n}")
    with tenant(academy):
        ids = list(Lead.objects.order_by("id").values_list("pk", flat=True))
        now = timezone.now()
        Lead.objects.filter(pk=ids[0]).update(next_follow_up_at=now - timedelta(days=2))
        Lead.objects.filter(pk=ids[1]).update(next_follow_up_at=now + timedelta(days=2))
    numbers = get(api, "leads/summary").json()
    for show in ("open", "unassigned", "not_called", "overdue", "today", "upcoming", "won", "lost"):
        assert get(api, "leads", show=show).json()["count"] == numbers[show], show
    assert (numbers["overdue"], numbers["upcoming"], numbers["open"]) == (1, 1, 3)
    assert get(api, "leads", planned=1).json()["count"] == 2
    assert get(api, "leads", search="Lead 2").json()["count"] == 1
    assert get(api, "leads", stage=stage_id(api, "New")).json()["count"] == 3
    assert get(api, "leads", stage="nonsense").status_code == 400


def test_becoming_a_student(api, tenant, academy, make_member):
    lead = add(api)
    url = f"leads/{lead['id']}"
    assert post(api, f"{url}/convert").status_code == 409  # no email yet
    patch(api, url, {"email": "asha@example.com"})
    r = post(api, f"{url}/convert")
    assert r.status_code == 200, r.json()
    assert r.json()["stage_kind"] == "won"
    student = get(api, f"students/{r.json()['student_id']}").json()
    assert (student["email"], student["status"]) == ("asha@example.com", "invited")
    assert post(api, f"{url}/convert").status_code == 409
    # Someone who is a student already is linked, not invited again.
    old = make_member(academy, "student", "old@example.com")
    again = add(api, "Old", "", email="old@example.com")
    r = post(api, f"leads/{again['id']}/convert")
    assert r.json()["student_id"] == str(old.public_id)
    # A trainer's email is refused, and nothing changes.
    make_member(academy, "trainer", "sir@example.com")
    sir = add(api, "Sir", "", email="sir@example.com")
    assert post(api, f"leads/{sir['id']}/convert").status_code == 409
    assert get(api, f"leads/{sir['id']}").json()["stage"] == "New"


def test_converting_needs_both_permissions(academy, make_caller):
    for codes in (("lead.view", "lead.create", "lead.update"),
                  ("lead.view", "lead.create", "student.create")):  # fmt: skip
        caller = make_caller(academy, *codes)
        lead = add(caller, "A", f"90000000{len(codes[2])}", email=f"{codes[2]}@example.com")
        assert post(caller, f"leads/{lead['id']}/convert").status_code == 403


def test_deleting(api, tenant, academy):
    lead = add(api)
    assert api.delete(f"{BASE}/leads/{lead['id']}/").status_code == 204
    with tenant(academy):
        assert not Lead.objects.exists() and not Activity.objects.exists()


# --- stages ------------------------------------------------------------------------------
def names(api):
    return [s["name"] for s in get(api, "lead-stages").json()["results"]]


def test_an_academy_shapes_its_own_stages(api):
    assert names(api) == ["New", "Contacted", "Interested", "Visit or demo", "Joined", "Lost"]
    r = post(api, "lead-stages", {"name": "Fee discussed"})
    assert r.status_code == 201 and names(api)[-3:] == ["Fee discussed", "Joined", "Lost"]
    new = r.json()["id"]
    post(api, f"lead-stages/{new}/move", {"up": True})
    assert names(api)[3:5] == ["Fee discussed", "Visit or demo"]
    assert post(api, "lead-stages", {"name": "new"}).status_code == 409
    assert patch(api, f"lead-stages/{new}", {"name": "Fees"}).status_code == 200
    assert api.delete(f"{BASE}/lead-stages/{new}/").status_code == 204
    add(api)
    assert get(api, "lead-stages").json()["results"][0]["leads"] == 1
    for name in ("New", "Joined", "Lost"):  # one in use, and two every pipeline needs
        assert api.delete(f"{BASE}/lead-stages/{stage_id(api, name)}/").status_code == 409


def test_one_open_stage_always_stays(api):
    for name in ("New", "Contacted", "Interested"):
        assert api.delete(f"{BASE}/lead-stages/{stage_id(api, name)}/").status_code == 204
    url = f"{BASE}/lead-stages/{stage_id(api, 'Visit or demo')}/"
    assert api.delete(url).status_code == 409


# --- leads that arrive by themselves ---------------------------------------------------------
def test_a_website_sends_a_lead(api, address, make_course, academy, tenant):
    make_course(academy, "Violin")
    visitor = APIClient()
    form = {"full_name": "Asha", "mobile": "9876543210", "course": "violin", "message": "Evenings?"}
    r = visitor.post(address, form)  # as a plain form sends it
    assert r.status_code == 201 and r["Access-Control-Allow-Origin"] == "*"
    assert r.json() == {"received": True}  # nothing about the academy's leads
    [lead] = get(api, "leads").json()["results"]
    assert (lead["name"], lead["course"], lead["source"]) == ("Asha", "Violin", "website")
    with tenant(academy):
        told = Notification.objects.get(kind="lead")
        assert told.link == f"/crm/leads/{lead['id']}" and told.recipient.status == "active"
    # Asking again adds to the history instead of making a second lead.
    assert visitor.post(address, {**form, "message": "x" * 5000}).status_code == 201
    assert get(api, "leads").json()["count"] == 1
    assert get(api, f"leads/{lead['id']}/activity").json()["count"] == 2
    assert get(api, "lead-integrations").json()["results"][0]["received"] == 2


def test_the_same_enquiry_sent_twice_is_kept_once(api, address):
    body = {"id": "fb-1", "first_name": "Asha", "last_name": "K", "email": "a@example.com"}
    for _ in range(2):
        assert post(APIClient(), address[8:-1], body).status_code == 201
    [lead] = get(api, "leads").json()["results"]
    assert lead["name"] == "Asha K"
    assert get(api, f"leads/{lead['id']}/activity").json()["count"] == 1


def test_bad_enquiries_and_addresses(api, address):
    visitor = APIClient()
    assert post(visitor, address[8:-1], {"name": "No contact"}).status_code == 400
    assert post(visitor, address[8:-1], [1, 2]).status_code == 400
    assert visitor.get(address).status_code == 405
    assert post(visitor, "webhooks/leads/wrong").status_code == 404
    [item] = get(api, "lead-integrations").json()["results"]
    url, body = f"lead-integrations/{item['id']}", {"name": "A", "phone": "9000000001"}
    new = post(api, f"{url}/renew").json()["path"]
    assert post(visitor, address[8:-1], body).status_code == 404
    patch(api, url, {"is_active": False})
    assert post(visitor, new[8:-1], body).status_code == 404
    patch(api, url, {"is_active": True})
    assert post(visitor, new[8:-1], body).status_code == 201


def test_an_address_cannot_be_flooded(address, monkeypatch):
    monkeypatch.setattr(EnquiryThrottle, "rate", "2/min")
    answers = [post(APIClient(), address[8:-1], {"name": "A", "phone": "9000000001"})
               for _ in range(3)]  # fmt: skip
    assert [r.status_code for r in answers] == [201, 201, 429]


def test_leads_go_to_the_chosen_person_while_they_work_there(api, make_caller, academy, tenant):
    caller = make_caller(academy)
    body = {"name": "Ads", "source": "facebook", "assign_to": str(caller.member.public_id)}
    path = post(api, "lead-integrations", body).json()["path"][8:-1]
    post(APIClient(), path, {"name": "A", "phone": "9000000001"})
    assert get(caller, "leads").json()["results"][0]["source"] == "facebook"
    with tenant(academy):
        assert Notification.objects.get(kind="lead").recipient_id == caller.member.pk
        Membership.objects.filter(pk=caller.member.pk).update(status="suspended")
    post(APIClient(), path, {"name": "B", "phone": "9000000002"})
    assert get(api, "leads", show="unassigned").json()["count"] == 1


def upload(api, text):
    file = SimpleUploadedFile("leads.csv", text.encode(), "text/csv")
    return api.post(f"{BASE}/leads/import/", {"file": file}, format="multipart")


def test_import(api):
    add(api)
    text = (
        "name,phone,email,source\n"
        "Asha again,+919876543210,,\n"
        "Binu,9000000001,,Facebook\n"
        "Binu twice,9000000001,,\n"
        "Cini,,CINI@example.com,walk_in\n"
    )
    assert upload(api, text).json() == {"created": 2, "skipped": 2}
    found = {x["name"]: x for x in get(api, "leads").json()["results"]}
    assert found["Binu"]["source"] == "facebook"
    assert found["Cini"]["email"] == "cini@example.com"
    bad = upload(api, "name,phone\nGood,9000000005\nNo number,\n")
    assert bad.status_code == 400 and "Row 3" in bad.json()["error"]["details"]["file"][0]
    assert upload(api, "a,b\n1,2\n").status_code == 400
    assert get(api, "leads").json()["count"] == 3


# --- reminders ------------------------------------------------------------------------------
def test_follow_up_reminders_are_sent_once(api, make_caller, academy, make_academy, tenant):
    caller = make_caller(academy)
    lead = add(api, assigned_to=str(caller.member.public_id))
    post(api, f"leads/{lead['id']}/follow-up", {"at": later()})
    assert services.send_due_reminders() == 0
    with tenant(academy):
        Lead.objects.update(next_follow_up_at=timezone.now() - timedelta(minutes=1))
    assert services.send_due_reminders() == 1
    assert services.send_due_reminders() == 0
    with tenant(academy):
        reminder = Notification.objects.get(title__startswith="Follow up now")
        assert reminder.recipient_id == caller.member.pk
    with tenant(make_academy(2)):
        assert not Notification.objects.exists()


# --- speed -------------------------------------------------------------------------------------
def test_query_counts_do_not_grow(api, tenant, academy):
    urls = [
        "leads",
        "leads/summary",
        "leads/stages",
        "calls",
        "crm/dashboard",
        "lead-stages",
        "lead-agents",
    ]

    def counts():
        found = []
        for url in urls:
            with CaptureQueriesContext(
                connection,
            ) as q:
                assert get(api, url).status_code == 200
            found.append(len(q))
        return found

    def more(start, n):
        for i in range(start, start + n):
            lead = add(api, f"L{i}", f"90000{i:05}", assigned_to=str(api.member.public_id))
            post(api, f"leads/{lead['id']}/call", {"status": "connected"})

    more(0, 1)
    counts()  # fills the cache of permissions
    before = counts()
    more(1, 8)
    assert counts() == before
    assert max(before) <= 9


def test_stages_are_made_for_every_new_academy(academy, tenant):
    with tenant(academy):
        assert Stage.objects.count() == 6 and not Integration.objects.exists()


def test_a_follow_up_can_be_now_or_have_no_time(api, tenant, academy):
    lead = add(api)
    url = f"leads/{lead['id']}/follow-up"
    r = post(api, url, {"at": timezone.now().isoformat()})  # what the form starts with
    assert r.status_code == 200 and r.json()["follow_up_has_time"]
    day = timezone.localtime(timezone.now(), ZoneInfo(academy.timezone)).date()
    r = post(api, url, {"on": str(day)})
    assert r.status_code == 200 and not r.json()["follow_up_has_time"]
    numbers = get(api, "leads/summary").json()
    assert (numbers["today"], numbers["overdue"]) == (1, 0)  # not late until the day is over
    assert post(api, url, {"on": str(day - timedelta(days=1))}).status_code == 409
    body = {"status": "call_back", "next_follow_up_on": str(day + timedelta(days=1))}
    r = post(api, f"leads/{lead['id']}/call", body).json()
    assert r["next_follow_up_at"] and not r["follow_up_has_time"]
    assert post(api, url, {"at": None}).json()["next_follow_up_at"] is None


def test_a_day_without_a_time_is_reminded_that_morning(api, tenant, academy):
    lead = add(api, assigned_to=str(api.member.public_id))
    with tenant(academy):
        row = Lead.objects.filter(public_id=lead["id"])
        row.update(follow_up_has_time=False, next_follow_up_at=timezone.now() + timedelta(hours=16))
        assert services.send_due_reminders() == 0
        row.update(next_follow_up_at=timezone.now() + timedelta(hours=14))
        assert services.send_due_reminders() == 1
        assert Notification.objects.get().title == "Follow up today: Asha"


# --- who followed up, and when -------------------------------------------------------------------
def rows(api, lead):
    return get(api, f"leads/{lead['id']}/follow-ups").json()["results"]


def test_every_follow_up_is_kept_with_who_planned_and_did_it(api, make_caller, academy):
    caller = make_caller(academy)
    me, them = api.member.user.full_name, caller.member.user.full_name
    lead = add(api, assigned_to=str(caller.member.public_id))
    url = f"leads/{lead['id']}"
    post(api, f"{url}/follow-up", {"at": later(), "note": "Send fees"})
    post(api, f"{url}/follow-up", {"at": later(days=2)})
    post(caller, f"{url}/call", {"status": "call_back", "next_follow_up_at": later(days=3)})
    body = {"note": "Sent on WhatsApp", "next_follow_up_at": later(days=4)}
    assert post(caller, f"{url}/follow-up/done", body).status_code == 200
    post(api, f"{url}/follow-up", {"at": None})

    found = rows(api, lead)
    assert [(r["status"], r["planned_by"], r["ended"]["by"]) for r in found] == [
        ("cancelled", them, me), ("done", them, them), ("done", me, them), ("moved", me, me),
    ]  # fmt: skip
    assert [r["note"] for r in found] == ["", "", "", "Send fees"]
    assert found[1]["ended"]["text"] == "Sent on WhatsApp"
    assert found[2]["ended"]["call_status"] == "call_back"

    o = get(api, f"{url}/overview").json()
    assert (o["calls"], o["connected"], o["follow_ups"], o["late"], o["next"]) == (1, 0, 2, 0, None)
    assert [(p["name"], p["calls"], p["follow_ups"]) for p in o["people"]] == [(them, 1, 2)]
    entry = get(api, f"{url}/activity").json()["results"][1]
    assert entry["ended"]["status"] == "done" and entry["planned"]["status"] == "cancelled"


def test_a_late_follow_up_says_how_late(api, tenant, academy):
    lead = add(api)
    url = f"leads/{lead['id']}"
    post(api, f"{url}/follow-up", {"at": later()})
    with tenant(academy):
        FollowUp.objects.update(due_at=timezone.now() - timedelta(days=2))
    post(api, f"{url}/call", {"status": "connected"})
    assert rows(api, lead)[0]["days_late"] == 2
    o = get(api, f"{url}/overview").json()
    assert (o["follow_ups"], o["late"], o["people"][0]["late"]) == (1, 1, 1)


def test_closing_a_lead_cancels_its_follow_up(api):
    lead = add(api)
    url = f"leads/{lead['id']}"
    assert get(api, f"{url}/overview").json()["people"] == []
    assert post(api, f"{url}/follow-up/done").status_code == 409  # none is planned
    post(api, f"{url}/follow-up", {"at": later()})
    post(api, f"{url}/move", {"stage": stage_id(api, "Interested")})
    assert get(api, f"{url}/overview").json()["next"]["status"] == "planned"
    post(api, f"{url}/move", {"stage": stage_id(api, "Lost"), "reason": "Fees"})
    assert rows(api, lead)[0]["status"] == "cancelled"


def test_looking_at_follow_ups_is_not_changing_them(api, academy, make_caller):
    viewer = make_caller(academy, "lead.view", "lead.view_all")
    lead = add(api)
    post(api, f"leads/{lead['id']}/follow-up", {"at": later()})
    assert len(rows(viewer, lead)) == 1
    assert post(viewer, f"leads/{lead['id']}/follow-up/done").status_code == 403


def test_one_lead_takes_the_same_queries_however_long_its_history(api):
    lead = add(api)
    url = f"leads/{lead['id']}"

    def work(times):
        for _ in range(times):
            post(api, f"{url}/call", {"status": "call_back", "next_follow_up_at": later()})
            post(api, f"{url}/follow-up/done", {"next_follow_up_at": later()})

    def counts():
        found = []
        for part in ("activity", "follow-ups", "overview"):
            with CaptureQueriesContext(connection) as q:
                assert get(api, f"{url}/{part}").status_code == 200
            found.append(len(q))
        return found

    work(1)
    counts()
    before = counts()
    work(5)
    assert counts() == before
    assert max(before) <= 9


def test_open_follow_ups_from_before_get_a_record(api, tenant, academy):
    from importlib import import_module

    from django.apps import apps

    lead = add(api)
    post(api, f"leads/{lead['id']}/follow-up", {"at": later()})
    with tenant(academy):
        FollowUp.objects.all().delete()
    for _ in range(2):  # running it again adds nothing
        import_module("crm.migrations.0005_open_follow_ups").forwards(apps, None)
    [row] = rows(api, lead)
    assert row["status"] == "planned" and row["planned_by"] == api.member.user.full_name


# --- many leads at once ---------------------------------------------------------------------------
def test_giving_many_leads_tells_the_person_once(api, make_caller, academy, tenant):
    caller = make_caller(academy)
    ids = [add(api, f"L{i}", f"90000{i:05}")["id"] for i in range(3)]
    body = {"leads": ids, "to": str(caller.member.public_id)}
    assert post(api, "leads/assign-many", body).json() == {"changed": 3}
    assert post(api, "leads/assign-many", body).json() == {"changed": 0}
    assert get(caller, "leads").json()["count"] == 3
    with tenant(academy):
        assert Notification.objects.get().title == "3 new leads for you"
    assert get(api, f"leads/{ids[0]}/activity").json()["results"][0]["kind"] == "assigned"
    assert post(api, "leads/assign-many", {"leads": ids, "to": None}).json() == {"changed": 3}
    assert post(api, "leads/assign-many", {"leads": [], "to": None}).status_code == 400
    assert post(caller, "leads/assign-many", body).status_code == 403


def test_moving_many_is_all_or_none(api):
    first, second = add(api), add(api, "Binu", "9000000002")
    ids, lost = [first["id"], second["id"]], stage_id(api, "Lost")
    assert post(api, "leads/move-many", {"leads": ids, "stage": lost}).status_code == 409
    body = {"leads": ids, "stage": lost, "reason": "Fees"}
    assert post(api, "leads/move-many", body).json() == {"changed": 2}
    add(api, "Binu again", "9000000002")  # so the old Binu cannot be opened
    r = post(api, "leads/move-many", {"leads": ids, "stage": stage_id(api, "New")})
    assert r.status_code == 409 and "Binu" in str(r.json())
    assert get(api, f"leads/{first['id']}").json()["stage"] == "Lost"


def test_many_leads_must_all_be_visible(api, api_for, make_academy, make_caller, academy):
    lead, caller, other = add(api), make_caller(academy), api_for(make_academy(2))
    mine, theirs = add(caller, "Mine", "9000000002"), add(other, "Theirs", "9000000003")
    stage = stage_id(api, "Contacted")
    for client, ids, to in (
        (caller, [mine["id"], lead["id"]], stage),
        (api, [lead["id"], theirs["id"]], stage),
    ):
        assert post(client, "leads/move-many", {"leads": ids, "stage": to}).status_code == 404
    body = {"leads": [lead["id"], theirs["id"]], "to": None}
    assert post(api, "leads/assign-many", body).status_code == 404
    body = {"leads": [theirs["id"]], "stage": stage}
    assert post(other, "leads/move-many", body).status_code == 400
    assert get(api, f"leads/{lead['id']}").json()["stage"] == "New"


def test_stage_counts_follow_the_list(api, make_caller, academy):
    caller = make_caller(academy)
    add(api)
    other = add(caller, "Binu", "9000000002")
    post(caller, f"leads/{other['id']}/move", {"stage": stage_id(api, "Contacted")})

    def counts(client, **params):
        rows = get(client, "leads/stages", **params).json()
        assert len(rows) == 6
        return {r["name"]: r["leads"] for r in rows if r["leads"]}

    assert counts(api) == {"New": 1, "Contacted": 1}
    assert counts(api, search="Asha") == counts(api, show="unassigned") == {"New": 1}
    assert counts(caller) == {"Contacted": 1}
