# ruff: noqa: F401, F811 - fixtures from the other test files
"""Printed score cards, and asking the academy for one or for a certificate."""

import pytest
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext

from certificates.models import Certificate, CertificateDesign, PaperRequest
from common.models import AuditLog
from courses.models import Course
from exams.models import Attempt, Exam
from tests.test_api_certificates import marked, mine, theirs
from tests.test_api_notifications import commit, mails, subjects, titles
from tests.test_api_progress import finish

DESIGN = "/api/v1/certificate-design/"
REQUESTS = "/api/v1/paper-requests/"
CARD = {"kind": "scorecard"}


def ask(student, kind="scorecard", **more):
    return student.post(mine(student, "request/"), {"kind": kind, **more}, format="json")


def waiting(client):
    return client.get(f"{REQUESTS}?status=requested").json()["results"]


def answer(client, request_id, **body):
    return client.post(f"{REQUESTS}{request_id}/decide/", body, format="json")


def paper(client, student, url=mine):
    return client.get(url(student, "certificate/?kind=scorecard"))


@pytest.mark.parametrize("kind", ["scorecard", "certificate"])
def test_asked_for_approved_and_issued(kind, student, api, trainer, mailoutbox, commit):
    name = {"scorecard": "Score card", "certificate": "Certificate"}[kind]
    url = mine(student, f"certificate/?kind={kind}")
    with commit():
        assert ask(student, kind, note="For a job").status_code == 204
    assert student.get(url).status_code == 404
    state = student.get(mine(student)).json()["papers"][kind]
    assert (state["held"], state["request"]["status"]) == (None, "requested")
    assert ask(student, kind).status_code == 409

    title = f"{name} request to approve: Violin"
    assert titles(api) == subjects(mailoutbox, api) == [title]
    assert "For a job" in mails(mailoutbox, api)[0].body
    assert titles(trainer) == []  # they cannot issue
    row = waiting(api)[0]
    assert (row["kind"], row["note"], row["course"]) == (kind, "For a job", "Violin")

    with commit():
        assert answer(api, row["id"], approve=True).status_code == 204
    assert titles(student) == subjects(mailoutbox, student) == [f"{name} issued: Violin"]
    assert waiting(api) == []
    assert student.get(url).json()["kind"] == kind
    state = student.get(mine(student)).json()["papers"][kind]
    assert state["held"]["number"] and state["request"] is None
    assert answer(api, row["id"], approve=True).status_code == 409


def test_declined_with_a_reason_and_asked_again(student, api, mailoutbox, commit):
    ask(student)
    pk = waiting(api)[0]["id"]
    assert answer(api, pk, approve=False).status_code == 400
    with commit():
        assert answer(api, pk, approve=False, reply="Finish the exam").status_code == 204
    assert titles(student) == ["Score card request declined: Violin"]
    assert "Finish the exam" in mails(mailoutbox, student)[-1].body
    state = student.get(mine(student)).json()["papers"]["scorecard"]
    assert (state["request"]["status"], state["request"]["reply"]) == (
        "declined",
        "Finish the exam",
    )
    assert paper(student, student).status_code == 404
    assert ask(student).status_code == 204
    # Issued without answering the request: it counts as approved.
    assert api.post(theirs(student, "issue/"), CARD, format="json").status_code == 204
    assert waiting(api) == []


def test_issued_later_all_the_same(student, api):
    ask(student)
    answer(api, waiting(api)[0]["id"], approve=False, reply="No")
    api.post(theirs(student, "issue/"), CARD, format="json")
    assert student.get(mine(student)).json()["papers"]["scorecard"]["request"] is None


def test_marks_stay_until_a_newer_one_is_issued(marked, api, world, tenant):
    finish(marked, world.videos[0])
    api.post(theirs(marked, "issue/"), CARD, format="json")
    first = paper(marked, marked).json()
    m = first["marks"]
    assert [(e["title"], e["passed"], e["status"]) for e in m["exams"]] == [
        ("Final", True, "marked"),
        ("Extra", None, ""),
    ]
    assert m["exams"][0]["score"]["marks"] == 9
    assert m["assignments"] == [
        {
            "title": "Physics",
            "score": {"marks": 15.5, "out_of": 20, "percent": 77.5, "grade": "B"},
        }
    ]
    assert (m["totals"]["all"]["percent"], m["progress"]) == (61.25, 50)
    with tenant(world.academy):
        exam = Exam.objects.get(title="Extra")
        Attempt.objects.create(
            academy=world.academy, exam=exam, enrollment=marked.enrollment, status="marked",
            score=10, max_score=10,
        )  # fmt: skip
    assert paper(marked, marked).json() == first
    assert ask(marked).status_code == 204
    assert answer(api, waiting(api)[0]["id"], approve=True).status_code == 204
    second = paper(marked, marked).json()
    assert second["number"] != first["number"]
    assert second["marks"]["exams"][1]["score"]["percent"] == 100
    held = Certificate.objects.all_tenants().filter(kind="scorecard", revoked_at=None)
    assert held.count() == 1


def test_certificate_and_score_card_are_separate(student, api):
    api.post(theirs(student, "issue/"), CARD, format="json")
    assert student.get(mine(student, "certificate/")).status_code == 404
    assert api.get("/api/v1/scorecards/?certificate=issued").json()["count"] == 0
    assert api.post(theirs(student, "issue/")).status_code == 204
    body = {**CARD, "reason": "Mistake"}
    assert api.post(theirs(student, "revoke/"), body, format="json").status_code == 204
    assert paper(student, student).status_code == 404
    assert student.get(mine(student, "certificate/")).status_code == 200
    assert ask(student, "certificate").status_code == 409  # already has one
    assert AuditLog.objects.filter(action="scorecard.revoked").count() == 1


def test_courses_without_certificates_still_have_score_cards(student):
    Course.objects.all_tenants().update(certificate_enabled=False)
    assert ask(student, "certificate").status_code == 409
    assert ask(student).status_code == 204
    assert ask(student, "diploma").status_code == 400
    assert student.post(mine(student, "request/"), {}, format="json").status_code == 400


def test_after_the_course_is_deleted(student, api, world):
    finish(student, world.videos[0])
    assert api.delete(f"/api/v1/courses/{world.course.public_id}/").status_code == 204
    assert ask(student, "certificate").status_code == 409
    assert ask(student).status_code == 204
    row = waiting(api)[0]
    assert row["course"] == "Violin"
    assert answer(api, row["id"], approve=True).status_code == 204
    found = paper(student, student).json()
    assert (found["course_title"], found["marks"]["progress"]) == ("Violin", 50)


def test_marks_are_kept_when_the_course_is_deleted(marked, api, world):
    before = marked.get(mine(marked)).json()
    api.post(theirs(marked, "issue/"), CARD, format="json")
    first = paper(marked, marked).json()["marks"]
    assert api.delete(f"/api/v1/courses/{world.course.public_id}/").status_code == 204
    after = marked.get(mine(marked)).json()
    for part in ("exams", "totals", "done", "total", "percent"):
        assert after[part] == before[part], part
    assert ask(marked).status_code == 204
    assert answer(api, waiting(api)[0]["id"], approve=True).status_code == 204
    assert paper(marked, marked).json()["marks"] == first


def test_who_may_ask_and_answer(student, make_student, trainer, api, api_for, make_academy, tenant):
    other = make_student()
    url = mine(student, "request/")
    for who in (other, trainer, api):
        assert who.post(url, CARD, format="json").status_code == 404
    ask(student)
    pk = waiting(api)[0]["id"]
    for who in (student, trainer):
        assert who.get(REQUESTS).status_code == 403
        assert answer(who, pk, approve=True).status_code == 403
        assert who.post(theirs(student, "issue/"), CARD, format="json").status_code == 403
    two = make_academy(2)
    stranger = api_for(two)
    assert stranger.get(REQUESTS).json()["count"] == 0
    assert answer(stranger, pk, approve=True).status_code == 404
    with tenant(two):
        assert not PaperRequest.objects.exists()
    assert paper(other, student).status_code == 404


def test_only_one_open_request(student, tenant, academy):
    ask(student)
    with tenant(academy), pytest.raises(IntegrityError), transaction.atomic():
        PaperRequest.objects.create(
            academy=academy, enrollment=student.enrollment, kind="scorecard"
        )


def test_filters(student, make_student, api, world):
    ask(student)
    ask(make_student(), "certificate")
    for query, count in (
        ("kind=scorecard", 1), ("status=approved", 0), ("search=violin", 2),
        (f"course={world.course.public_id}", 2),
    ):  # fmt: skip
        assert api.get(f"{REQUESTS}?{query}").json()["count"] == count, query


def test_queries_do_not_grow(student, make_student, api):
    def measure():
        with CaptureQueriesContext(connection) as ctx:
            assert api.get(f"{REQUESTS}?status=requested").status_code == 200
        return len(ctx)

    ask(student)
    measure()
    few = measure()
    for _ in range(4):
        ask(make_student())
    assert measure() == few


# --- the design ----------------------------------------------------------------------
def design(client):
    return client.get(f"{DESIGN}?kind=scorecard").json()


def save(client, layout, kind="scorecard"):
    return client.put(f"{DESIGN}?kind={kind}", layout, format="json")


def test_each_kind_has_its_own_design(student, api):
    data = design(api)
    for starter in data["starters"]:
        assert save(api, starter["layout"]).status_code == 204
        assert design(api)["layout"] == starter["layout"]
    wide = data["starters"][1]["layout"]
    usual = api.get(DESIGN).json()["layout"]
    assert save(api, usual, "certificate").status_code == 204
    assert CertificateDesign.objects.all_tenants().filter(is_current=True).count() == 2
    api.post(theirs(student, "issue/"), CARD, format="json")
    assert save(api, data["starters"][0]["layout"]).status_code == 204
    assert paper(student, student).json()["layout"] == wide  # an issued one never changes
    assert api.get(f"{DESIGN}?kind=x").status_code == 400


def test_bad_score_card_designs(api, trainer):
    good = design(api)["layout"]
    table = next(i for i in good["items"] if i["type"] == "table")
    rest = [i for i in good["items"] if i["type"] != "table"]
    assert save(api, {**good, "items": rest}).status_code == 409
    assert save(api, {**good, "items": [*good["items"], table]}).status_code == 409
    certificate = api.get(DESIGN).json()["layout"]
    certificate["items"].append(table)
    assert save(api, certificate, "certificate").status_code == 409
    for change in ({"columns": ["x"]}, {"size": 1}, {"head_color": "red"}, {"font": "x"}):
        bad = {**good, "items": [*rest, {**table, **change}]}
        assert save(api, bad).status_code == 400, change
    fewer = {**good, "items": [*rest, {**table, "columns": ["grade", "marks", "marks"]}]}
    assert save(api, fewer).status_code == 204
    assert design(api)["layout"]["items"][-1]["columns"] == ["marks", "grade"]
    assert save(trainer, good).status_code == 403
