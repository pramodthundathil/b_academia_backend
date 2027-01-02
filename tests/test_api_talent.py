# ruff: noqa: F811 - fixtures shared with test_api_hr
"""Hiring, reviews, goals, training, assets, notices and feedback."""

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from hr.models import Department, Employee
from notifications.models import Notification
from rbac.models import Role
from talent.models import Feedback, Resume
from tests.test_api_hr import (  # noqa: F401
    _today,
    add,
    get,
    make_hr,
    named,
    ok,
    patch,
    post,
    refused,
)


@pytest.fixture(autouse=True)
def _media(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


@pytest.fixture
def worker(make_hr, academy):
    return make_hr(academy)


def delete(api, url):
    return api.delete(f"/api/v1/{url}/")


def send_file(api, url, **body):
    return api.post(f"/api/v1/{url}/", body, format="multipart")


def last_note(member):
    return Notification.objects.all_tenants().filter(recipient=member).latest("id").title


def candidate(api, name="Ravi"):
    vacancy = ok(post(api, "hr/vacancies", {"title": "Violin teacher", "type": "probation"}), 201)
    cv = SimpleUploadedFile("cv.txt", b"resume")
    body = {"vacancy": vacancy["id"], "name": name, "email": f"{name}@example.com", "resume": cv}
    return ok(send_file(api, "hr/candidates", **body), 201)


# --- hiring ---------------------------
def test_from_candidate_to_employee(api, worker, make_hr, academy, client, tenant):
    found = candidate(api)
    one = f"hr/candidates/{found['id']}"
    link = found["files"][0]["link"]
    assert client.get(link).status_code == 200
    body = {"candidate": found["id"], "interviewer": worker.employee, "at": "2027-01-22T10:00:00Z"}
    ok(post(api, "hr/interviews", {**body, "place": "Room 2"}), 201)
    assert last_note(worker.member) == "Interview: Ravi"
    [mine] = ok(get(worker, "my-hr/interviews"))["results"]
    assert client.get(mine["files"][0]["link"]).status_code == 200  # the interviewer needs it
    from courses import files

    other = make_hr(academy)
    resume = Resume.objects.all_tenants().get()
    assert client.get(files.link_for(resume, other.member)).status_code == 404
    assert post(other, f"my-hr/interviews/{mine['id']}/score", {"score": 5}).status_code == 404
    ok(post(worker, f"my-hr/interviews/{mine['id']}/score", {"score": 4, "feedback": "Good"}))
    seen = ok(get(api, one))
    assert (seen["score"], seen["stage"]) == (4, "interview")
    refused(post(api, f"{one}/hire", {"joined_on": "2027-02-01"}), "Select")
    ok(post(api, f"{one}/move", {"stage": "selected"}))
    refused(post(api, f"{one}/move", {"stage": "hired"}), "Use Hire")
    limited = make_hr(academy, "recruitment.manage")
    assert post(limited, f"{one}/hire", {"joined_on": "2027-02-01"}).status_code == 403
    with tenant(academy):
        role = str(Role.objects.get(base_type="trainer").public_id)
    new = ok(post(api, f"{one}/hire", {"joined_on": "2027-02-01", "role": role}), 201)["employee"]
    person = ok(get(api, f"hr/employees/{new}"))
    assert (person["name"], person["job_title"], person["type"]) == (
        "Ravi", "Violin teacher", "probation",
    )  # fmt: skip
    assert person["account"]["kind"] == "trainer"
    refused(post(api, f"{one}/move", {"stage": "rejected"}), "already")
    refused(delete(api, one), "employee")
    assert ok(get(api, "hr/candidates/summary"))["hired"] == 1


def test_forgetting_a_candidate_removes_the_file(api, settings, django_capture_on_commit_callbacks):
    found = candidate(api)
    with django_capture_on_commit_callbacks(execute=True):
        assert delete(api, f"hr/candidates/{found['id']}").status_code == 204
    assert not [p for p in settings.MEDIA_ROOT.rglob("*") if p.is_file()]
    vacancy = ok(get(api, "hr/vacancies"))["results"][0]["id"]
    assert delete(api, f"hr/vacancies/{vacancy}").status_code == 204


# --- reviews and goals ---------------------------
@pytest.fixture
def boss(make_hr, academy, worker, tenant):
    found = make_hr(academy)
    with tenant(academy):
        Employee.objects.filter(public_id=worker.employee).update(
            manager=Employee.objects.get(public_id=found.employee)
        )
    return found


ROUND = {"name": "2026", "first": "2026-01-01", "last": "2026-12-31"}


def test_review_from_self_to_done(api, boss, worker):
    ok(post(api, "hr/review-rounds", ROUND), 201)
    assert last_note(worker.member) == "Your review: 2026"
    [mine] = ok(get(worker, "my-hr/reviews"))["results"]
    one = ok(get(worker, f"my-hr/reviews/{mine['id']}"))
    scores = {x["id"]: 4 for x in one["scores"]}
    assert "Teaching and clarity" not in [x["name"] for x in one["scores"]]  # only for trainers
    refused(post(worker, f"my-hr/reviews/{mine['id']}/own", {"scores": {}}), "each line")
    ok(post(worker, f"my-hr/reviews/{mine['id']}/own", {"scores": scores, "own_words": "Busy"}))
    assert last_note(boss.member).startswith("To review")
    [row] = ok(get(boss, "my-hr/team-reviews", show="manager"))["results"]
    url = f"my-hr/team-reviews/{row['id']}"
    assert post(worker, f"{url}/rate", {"scores": scores}).status_code == 404
    first, *rest = scores
    given = {first: 1, **dict.fromkeys(rest, 5)}
    body = {"scores": given, "feedback": "Well done", "advice": "raise", "raise_percent": "8"}
    done = ok(post(boss, f"{url}/rate", body))
    assert done["rating"] == 4.0  # 1, 5, 5 and 5
    seen = ok(get(worker, f"my-hr/reviews/{mine['id']}"))
    assert seen["feedback"] == "Well done" and "advice" not in seen
    assert last_note(api.member).startswith("A raise suggested")
    assert ok(get(api, "hr/reviews/summary"))["advice"] == 1


def test_what_the_reviewer_writes_is_hidden_until_done(api, boss, worker, tenant, academy):
    round = ok(post(api, "hr/review-rounds", ROUND), 201)["id"]
    [mine] = ok(get(worker, "my-hr/reviews"))["results"]
    with tenant(academy):
        from talent.models import Review

        Review.objects.filter(public_id=mine["id"]).update(feedback="Secret")
    assert ok(get(worker, f"my-hr/reviews/{mine['id']}"))["feedback"] == ""
    ok(post(api, f"hr/review-rounds/{round}/state", {"is_open": False}))
    refused(post(worker, f"my-hr/reviews/{mine['id']}/own", {"scores": {}}), "closed")


def test_goals_of_a_team(api, boss, worker):
    body = {
        "employee": worker.employee,
        "name": "Admissions",
        "target": "30",
        "due_on": "2027-03-31",
    }
    goal = ok(post(boss, "my-hr/team-goals", body), 201)["id"]
    assert post(worker, "my-hr/team-goals", body).status_code == 404  # not their own manager
    assert post(boss, "my-hr/team-goals", {**body, "employee": boss.employee}).status_code == 404
    assert [x["id"] for x in ok(get(boss, "my-hr/team-goals/team"))["results"]] == [worker.employee]
    ok(post(worker, f"my-hr/goals/{goal}/reached", {"reached": "30"}))
    assert ok(get(api, "hr/goals/summary"))["achieved"] == 1


# --- training ---------------------------
def test_training(api, worker):
    body = {"name": "Child safety", "first": "2027-02-01", "last": "2027-01-31"}
    assert post(api, "hr/trainings", body).status_code == 400
    one = ok(post(api, "hr/trainings", {**body, "last": "2027-02-02"}), 201)["id"]
    people = {"employees": [worker.employee]}
    assert ok(post(api, f"hr/trainings/{one}/people", people), 201)["added"] == 1
    assert ok(post(api, f"hr/trainings/{one}/people", people), 201)["added"] == 0
    [mine] = ok(get(worker, "my-hr/trainings"))["results"]
    assert get(worker, f"my-hr/trainings/{mine['id']}").status_code == 404  # no certificate yet
    ok(patch(api, f"hr/trainees/{mine['id']}", {"status": "completed", "score": 90}))
    assert ok(get(worker, f"my-hr/trainings/{mine['id']}"))["score"] == 90
    refused(delete(api, f"hr/trainings/{one}"), "took part")


# --- assets ---------------------------
def test_assets(api, worker):
    one = ok(post(api, "hr/assets", {"name": "Laptop", "kind": "computer", "tag": "L1"}), 201)["id"]
    give = {"employee": worker.employee, "day": "2027-01-20"}
    ok(post(api, f"hr/assets/{one}/lend", give))
    refused(post(api, f"hr/assets/{one}/lend", give), "not free")
    assert ok(get(worker, "my-hr/assets"))["results"][0]["tag"] == "L1"
    back = {"status": "damaged", "day": "2027-01-20"}
    refused(post(api, f"hr/assets/{one}/take-back", back), "what happened")
    ok(post(api, f"hr/assets/{one}/take-back", {**back, "note": "Screen"}))
    ok(post(api, f"hr/assets/{one}/take-back", {"status": "free", "day": "2027-01-20"}))
    moves = ok(get(api, f"hr/assets/{one}/moves"))["results"]
    assert [m["what"] for m in moves] == ["In use again", "Damaged", "Given"]
    refused(delete(api, f"hr/assets/{one}"), "history")


# --- notices and feedback ---------------------------
def test_notices_reach_who_they_are_for(api, worker, make_hr, academy, tenant, client):
    music = ok(post(api, "hr/departments", {"name": "Music"}), 201)["id"]
    other = make_hr(academy)
    with tenant(academy):
        Employee.objects.filter(public_id=worker.employee).update(
            department=Department.objects.get(public_id=music)
        )
    paper = SimpleUploadedFile("policy.txt", b"rules")
    one = ok(send_file(
        api, "hr/notices", kind="policy", title="Child safety", department=music,
        must_agree=True, files=paper,
    ), 201)["id"]  # fmt: skip
    assert last_note(worker.member) == "Policy: Child safety"
    assert ok(get(other, "my-hr/notices"))["count"] == 0
    assert get(other, f"my-hr/notices/{one}").status_code == 404
    assert ok(get(worker, "my-hr/notices", show="unread"))["count"] == 1
    seen = ok(get(worker, f"my-hr/notices/{one}"))
    assert seen["is_read"] and client.get(seen["files"][0]["link"]).status_code == 200
    assert ok(get(api, f"hr/notices/{one}/readers", show="missing"))["count"] == 1
    assert ok(post(worker, f"my-hr/notices/{one}/agree"))["agreed_at"]
    assert ok(get(api, f"hr/notices/{one}"))["agreed"] == 1
    assert post(api, "hr/notices", {"kind": "news", "title": "Empty"}).status_code == 400


def test_anonymous_feedback_keeps_nobody(api, worker):
    body = {"kind": "complaint", "body": "Too hot", "is_anonymous": True}
    ok(post(worker, "my-hr/feedback", body), 201)
    found = Feedback.objects.all_tenants().get()
    assert found.employee is None
    assert ok(get(worker, "my-hr/feedback"))["count"] == 0
    [row] = ok(get(api, "hr/feedback"))["results"]
    assert row["employee"] == ""
    from common.models import AuditLog

    assert not AuditLog.objects.filter(object_id=str(found.public_id)).exists()
    named_one = ok(post(worker, "my-hr/feedback", {"kind": "idea", "body": "Fans"}), 201)["id"]
    ok(post(api, f"hr/feedback/{named_one}/answer", {"answer": "Ordered"}))
    assert last_note(worker.member) == "Your message was answered"


# --- borders ---------------------------
LISTS = [
    "vacancies", "candidates", "interviews", "criteria", "review-rounds", "reviews", "goals",
    "trainings", "trainees", "assets", "notices", "feedback",
]  # fmt: skip


def test_other_academies_and_people_without_permission(
    api, worker, make_academy, api_for, academy, django_assert_max_num_queries
):
    for n in range(6):
        candidate(api, f"Ravi{n}")
    other = api_for(make_academy(2))
    for page in LISTS:
        assert get(worker, f"hr/{page}").status_code == 403
        ok(get(api, f"hr/{page}"))
        if page != "criteria":  # every academy starts with its own
            assert ok(get(other, f"hr/{page}"))["count"] == 0
    found = ok(get(api, "hr/candidates"))["results"][0]["id"]
    assert get(other, f"hr/candidates/{found}").status_code == 404
    with django_assert_max_num_queries(8):
        get(api, "hr/candidates")
    student = api_for(academy, "student")
    for page in ("notices", "feedback", "reviews", "assets", "trainings"):
        assert get(student, f"my-hr/{page}").status_code == 404


def test_overview_counts_hiring(api):
    candidate(api)
    assert ok(get(api, "hr/reports"))["hiring"]["open_vacancies"] == 1
