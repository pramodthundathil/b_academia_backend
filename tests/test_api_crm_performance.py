from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from crm.models import Activity, CallStatus, FollowUp, Lead, Stage
from rbac.models import Membership, Permission, Role

BASE = "/api/v1"
URL = "crm/performance"
NOW = datetime(2027, 1, 20, 12, tzinfo=ZoneInfo("Asia/Kolkata"))


def get(api, url, **params):
    return api.get(f"{BASE}/{url}/", params)


@pytest.fixture(autouse=True)
def _now(monkeypatch):
    """A fixed day, so that days and months do not depend on when the tests run."""
    monkeypatch.setattr("crm.performance.timezone.now", lambda: NOW)


@pytest.fixture
def caller(api_for, make_member, tenant, academy):
    """Someone who sees only the leads given to them."""
    with tenant(academy):
        role = Role.objects.create(academy=academy, name="Caller", base_type="custom")
        role.permissions.set(Permission.objects.filter(codename="lead.view"))
    return api_for(academy, make_member(academy, "custom", role=role))


@pytest.fixture
def work(tenant):
    """Calls and closed leads of a person, on a day."""

    def add(member, *, at=NOW, calls=(), joined=0, lost=0, late=None):
        academy = member.academy
        with tenant(academy):
            stages = {s.kind: s for s in Stage.objects.order_by("-order")}
            kinds = ["open", *["won"] * joined, *["lost"] * lost]
            leads = [
                Lead.objects.create(
                    academy=academy, name=kind, stage=stages[kind], assigned_to=member,
                    closed_at=None if kind == "open" else at,
                )
                for kind in kinds
            ]  # fmt: skip
            for status in calls:
                entry = Activity.objects.create(
                    academy=academy, lead=leads[0], kind="call", call_status=status,
                    by_user=member.user, duration_minutes=2,
                )  # fmt: skip
                Activity.objects.filter(pk=entry.pk).update(created_at=at)
            if late is not None:
                FollowUp.objects.create(
                    academy=academy, lead=leads[0], status="done", due_at=at, ended_in=entry,
                    days_late=late,
                )  # fmt: skip
        return leads

    return add


def rows(api, **params):
    return get(api, URL, **params).json()["results"]


def test_the_leaderboard_ranks_people(api, api_for, academy, work):
    a, b, c = (api_for(academy, "staff").member for _ in range(3))
    work(a, joined=2, lost=2, calls=["connected"], late=3)
    work(b, joined=2, lost=0, calls=["connected", "busy", "connected"])
    work(c, joined=1, lost=0, calls=["busy"] * 4)

    def order(**params):
        names = {str(m.public_id): n for m, n in ((a, "a"), (b, "b"), (c, "c"))}
        return [(names[r["id"]], r["rank"]) for r in rows(api, **params) if r["id"] in names]

    assert order() == order(by="nonsense") == [("b", 1), ("a", 1), ("c", 3)]
    assert order(by="calls") == [("c", 1), ("b", 2), ("a", 3)]
    assert order(by="connected") == [("b", 1), ("a", 2), ("c", 3)]
    assert order(by="conversion") == [("b", 1), ("c", 1), ("a", 3)]
    assert order(by="follow_ups")[0] == ("a", 1)
    first = rows(api)[0]
    assert [first[k] for k in ("calls", "connected", "joined", "conversion")] == [3, 2, 2, 100]
    # Someone who has done nothing is there too, last and without a rate.
    assert rows(api, by="conversion")[-1]["conversion"] is None


def test_someone_who_left_stays_for_the_days_they_worked(api, api_for, academy, work):
    gone = api_for(academy, "staff").member
    idle = api_for(academy, "staff").member
    trainer = api_for(academy, "trainer").member
    work(gone, calls=["busy"])
    for member in (gone, idle):
        member.status = "suspended"
        member.save()
    ids = {r["id"] for r in rows(api)}
    assert str(gone.public_id) in ids
    assert not ids & {str(idle.public_id), str(trainer.public_id)}


def test_days_are_the_academys_and_both_ends_count(api, work):
    zone = ZoneInfo("Asia/Kolkata")
    for at in (
        datetime(2027, 1, 4, 23, 59, tzinfo=zone),
        datetime(2027, 1, 5, 0, 1, tzinfo=zone),  # still the 4th in UTC
        datetime(2027, 1, 6, 23, 59, tzinfo=zone),
        datetime(2027, 1, 7, 0, 0, tzinfo=zone),
    ):
        work(api.member, at=at, calls=["connected"], joined=1)
    days = {"from": "2027-01-05", "to": "2027-01-06"}
    body = get(api, f"{URL}/me", **days).json()
    assert body["numbers"]["calls"] == body["numbers"]["joined"] == 2
    assert [(t["start"], t["calls"], t["joined"]) for t in body["trend"]] == [
        ("2027-01-05", 1, 1),
        ("2027-01-06", 1, 1),
    ]
    assert rows(api, **days)[0]["calls"] == 2
    me = str(api.member.public_id)
    assert get(api, "calls", agent=me, **days).json()["count"] == 2
    closed = {"closed_from": days["from"], "closed_to": days["to"]}
    found = get(api, "leads", assigned_to=me, ordering="-closed", **closed).json()
    assert found["count"] == 2 and found["results"][0]["closed_at"] > "2027-01-06"


@pytest.mark.parametrize(
    "first, unit, bars",
    [("2026-12-21", "day", 31), ("2026-12-20", "week", 6), ("2026-07-10", "month", 7)],
)
def test_a_long_period_has_wider_bars(api, work, first, unit, bars):
    start = datetime.fromisoformat(f"{first}T10:00+05:30")
    for at in (start, NOW):
        work(api.member, at=at, calls=["connected"], joined=1)
    body = get(api, f"{URL}/summary", **{"from": first}).json()
    assert body["unit"] == unit and len(body["trend"]) == bars
    assert body["trend"][0]["start"] == first
    assert body["trend"][0]["calls"] == body["trend"][-1]["calls"] == 1
    assert sum(t["joined"] for t in body["trend"]) == 2


def test_the_numbers_of_one_person(api, api_for, academy, work):
    member = api_for(academy, "staff").member
    work(member, calls=["connected", "busy", "connected"], joined=1, lost=2, late=2)
    work(api.member, calls=["connected"], joined=1)
    body = get(api, f"{URL}/{member.public_id}").json()
    assert body["name"] == member.user.full_name
    numbers = body["numbers"]
    assert numbers == {
        "calls": 3, "connected": 2, "connected_percent": 67, "minutes": 6, "follow_ups": 1,
        "late": 1, "new_leads": 4, "joined": 1, "lost": 2, "joined_with_nobody": 0,
        "conversion": 33,
    }  # fmt: skip
    statuses = {s["status"]: s["calls"] for s in body["call_statuses"]}
    assert set(statuses) == set(CallStatus.values)
    assert statuses["connected"] == 2 and statuses["busy"] == 1
    assert sum(s["leads"] for s in body["stages"]) == 4
    team = get(api, f"{URL}/summary").json()["numbers"]
    assert team["calls"] == 4 and team["joined"] == 2


def test_leads_that_joined_with_nobody_are_told(api, work, tenant, academy):
    [_, won] = work(api.member, joined=1)
    with tenant(academy):
        Lead.objects.filter(pk=won.pk).update(assigned_to=None)
    assert get(api, f"{URL}/summary").json()["numbers"]["joined_with_nobody"] == 1


def test_bad_days_are_refused(api):
    for params in (
        {"from": "soon"},
        {"to": "2027-02-31"},
        {"from": "2027-01-10", "to": "2027-01-09"},
        {"from": "2027-03-01"},
        {"from": "2025-01-01"},
    ):
        for url in (URL, f"{URL}/summary", f"{URL}/me", "calls"):
            assert get(api, url, **params).status_code == 400, (url, params)
    # Later than today is today.
    assert get(api, f"{URL}/me", to="9999-12-31").json()["to"] == "2027-01-20"
    assert get(api, "calls", agent="nobody").status_code == 400


def test_who_may_see_whom(api, caller, api_for, academy, work):
    work(caller.member, calls=["connected"])
    for url in (URL, f"{URL}/summary", f"{URL}/{api.member.public_id}"):
        assert get(caller, url).status_code in (403, 404)
    mine = get(caller, f"{URL}/me").json()
    assert mine["numbers"]["calls"] == 1
    assert get(caller, f"{URL}/{mine['id']}").status_code == 200
    for kind in ("trainer", "student"):
        client = api_for(academy, kind)
        for url in (URL, f"{URL}/summary", f"{URL}/me"):
            assert get(client, url).status_code == 403


def test_academies_are_separate(api, api_for, make_academy, make_member, work, tenant):
    work(api.member, calls=["connected"], joined=1, late=0)
    second = make_academy(2)
    other = api_for(second)
    # The same person can work at both.
    with tenant(second):
        role = Role.objects.get(base_type="staff", is_system=True)
        both = Membership.objects.create(
            academy=second, user=api.member.user, role=role, status="active"
        )
    assert {r["calls"] + r["joined"] + r["follow_ups"] for r in rows(other)} == {0}
    numbers = get(other, f"{URL}/summary").json()["numbers"]
    assert not any(numbers.values())
    assert not any(get(other, f"{URL}/{both.public_id}").json()["numbers"].values())
    assert get(other, f"{URL}/{api.member.public_id}").status_code == 404
    assert get(other, "crm/follow-ups").json()["count"] == 0
    assert get(api, "calls", agent=str(both.public_id)).json()["count"] == 0
    assert str(api.member.public_id) not in get(other, URL).content.decode()


def test_queries_do_not_grow(api, api_for, academy, work):
    urls = [URL, f"{URL}/summary", f"{URL}/me", "crm/follow-ups"]

    def counts():
        found = []
        for url in urls:
            with CaptureQueriesContext(connection) as q:
                assert get(api, url).status_code == 200
            found.append(len(q))
        return found

    work(api.member, calls=["connected"], joined=1, late=0)
    counts()
    before = counts()
    for n in range(4):
        member = api_for(academy, "staff").member
        for m in (member, api.member):
            work(
                m, at=NOW - timedelta(days=n), calls=["busy", "connected"], joined=1, lost=1, late=1
            )
    assert counts() == before
    assert max(before) <= 12


def test_the_list_has_pages(api, api_for, academy):
    for _ in range(3):
        api_for(academy, "staff")
    body = get(api, URL, page_size=2).json()
    assert len(body["results"]) == 2 and body["count"] >= 4 and body["next"]


def test_a_caller_sees_their_own_rank_but_nobody_elses(api, caller, api_for, academy, work):
    first, equal = (api_for(academy, "staff").member for _ in range(2))
    work(first, calls=["connected"] * 3, joined=2, lost=1)
    work(equal, calls=["busy"], joined=1, lost=2)
    work(caller.member, calls=["busy"], joined=1, lost=2)
    mine = get(caller, f"{URL}/me").json()
    assert mine["people"] == get(api, URL).json()["count"]
    assert mine["ranks"] == {
        "joined": 2, "conversion": 2, "calls": 2, "connected": None, "follow_ups": None,
    }  # fmt: skip
    assert first.user.full_name not in str(mine)
    # The same place as on the leaderboard.
    for by in ("joined", "conversion", "calls"):
        row = next(r for r in rows(api, by=by) if r["id"] == mine["id"])
        assert row["rank"] == mine["ranks"][by]
    idle = api_for(academy, "staff")
    assert set(get(idle, f"{URL}/me").json()["ranks"].values()) == {None}


def test_every_number_opens_as_many_rows(api, caller, api_for, academy, work):
    """What the page links to has exactly what the number counted."""
    old = NOW - timedelta(days=50)
    for member in (api.member, caller.member):
        for at in (old, NOW):
            work(at=at, member=member, calls=["connected", "busy"], joined=2, lost=1, late=1)
    days = {"from": "2027-01-01", "to": "2027-01-20"}
    closed = {"closed_from": days["from"], "closed_to": days["to"]}
    added = {"added_from": days["from"], "added_to": days["to"]}

    def count(client, url, **params):
        return get(client, url, **params).json()["count"]

    me = str(caller.member.public_id)
    for client, url, calls, leads in (
        (api, f"{URL}/summary", {}, {}),
        (api, f"{URL}/{me}", {"agent": me}, {"assigned_to": me}),
        (caller, f"{URL}/me", {"agent": me}, {"assigned_to": me}),
    ):
        n = get(client, url, **days).json()["numbers"]
        assert n["calls"] and n["follow_ups"] and n["joined"] and n["new_leads"]
        assert count(client, "calls", **calls, **days) == n["calls"]
        assert count(client, "calls", status="connected", **calls, **days) == n["connected"]
        assert count(client, "crm/follow-ups", **calls, **days) == n["follow_ups"]
        assert count(client, "crm/follow-ups", show="late", **calls, **days) == n["late"]
        assert count(client, "leads", **leads, **added) == n["new_leads"]
        assert count(client, "leads", show="won", **leads, **closed) == n["joined"]
        assert count(client, "leads", show="lost", **leads, **closed) == n["lost"]
    assert count(caller, "crm/follow-ups") == 2  # not those of other people's leads
    assert get(api_for(academy, "trainer"), "crm/follow-ups").status_code == 403
