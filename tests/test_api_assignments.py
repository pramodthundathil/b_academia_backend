from datetime import timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from assignments.models import Assignment, Submission
from tests.test_api_progress import course_url

PDF = b"%PDF-1.4 my work"


@pytest.fixture
def media_files(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    return tmp_path


@pytest.fixture
def make_assignment(world, trainer):
    def make(title="Essay", **extra):
        body = {"subject": str(world.subject.public_id), "title": title, "max_marks": 20, **extra}
        r = trainer.post("/api/v1/assignments/", body, format="json")
        assert r.status_code == 201, r.json()
        return f"/api/v1/learn/assignments/{r.json()['id']}/"

    return make


def hand_in(student, url, text="<p>My answer</p>"):
    return student.put(url, {"text": text, "hand_in": True}, format="json")


def attach(student, url, name="work.pdf", data=PDF):
    return student.post(f"{url}files/", {"file": SimpleUploadedFile(name, data)})


def my_list(student, world, query=""):
    return student.get(f"{course_url(world)}assignments/{query}").json()["results"]


def test_open_at_any_time_even_for_a_locked_lesson(student, world, make_assignment):
    url = make_assignment(lesson=str(world.lessons[1].public_id))
    assert student.get(course_url(world)).json()["subjects"][0]["lessons"][1]["state"] == "locked"
    assert [a["state"] for a in my_list(student, world)] == ["todo"]
    assert hand_in(student, url).status_code == 200


def test_hand_in_mark_and_see_the_result(student, trainer, world, make_assignment):
    url = make_assignment()
    r = student.put(url, {"text": "<p>Half</p><script>x()</script>"}, format="json")
    assert r.json()["work"]["text"] == "<p>Half</p>" and r.json()["state"] == "draft"
    assert trainer.get("/api/v1/submissions/").json()["count"] == 0  # drafts are private
    assert hand_in(student, url).json()["state"] == "submitted"
    assert hand_in(student, url).status_code == 409  # only once
    row = trainer.get("/api/v1/submissions/?status=submitted").json()["results"][0]
    one = f"/api/v1/submissions/{row['id']}/"
    assert trainer.get(one).json()["text"] == "<p>My answer</p>"
    too_many = {"marks": "21"}
    assert trainer.post(f"{one}grade/", too_many, format="json").status_code == 409
    body = {"marks": "15.5", "feedback": "Good"}
    assert trainer.post(f"{one}grade/", body, format="json").json()["status"] == "graded"
    seen = student.get(url).json()
    assert (seen["state"], seen["marks"]) == ("graded", "15.50")
    assert seen["work"]["feedback"] == "Good"
    assert my_list(student, world, "?show=todo") == []
    marks = student.get(f"{course_url(world)}marks/").json()["assignments"]
    assert [(m["total"], m["handed_in"], m["marks"], m["out_of"]) for m in marks] == [
        (1, 1, 15.5, 20)
    ]


def test_work_can_be_sent_back(student, trainer, make_assignment):
    url = make_assignment(due_at=(timezone.now() - timedelta(days=1)).isoformat(), allow_late=True)
    assert hand_in(student, url).json()["work"]["is_late"]
    pk = trainer.get("/api/v1/submissions/").json()["results"][0]["id"]
    back = f"/api/v1/submissions/{pk}/send-back/"
    assert trainer.post(back, {}, format="json").status_code == 400  # say why
    assert trainer.post(back, {"feedback": "Add more"}, format="json").status_code == 200
    assert student.get(url).json()["state"] == "returned"
    assert hand_in(student, url, "<p>More</p>").json()["state"] == "submitted"


def test_due_date_can_be_final(student, world, make_assignment):
    url = make_assignment(
        due_at=(timezone.now() - timedelta(minutes=1)).isoformat(), allow_late=False
    )
    assert my_list(student, world)[0]["state"] == "closed"
    assert hand_in(student, url).status_code == 409


def test_files(
    student,
    make_student,
    trainer,
    make_assignment,
    media_files,
    client,
    django_capture_on_commit_callbacks,
):
    url = make_assignment(answer_type="file")
    assert hand_in(student, url).status_code == 409  # a file is needed
    assert attach(student, url, "virus.exe").status_code == 409
    assert attach(student, url, "fake.pdf", b"not a pdf").status_code == 409
    first = attach(student, url).json()
    second = attach(student, url, "two.pdf").json()
    with django_capture_on_commit_callbacks(execute=True):  # files go when the change is saved
        assert student.delete(f"{url}files/{second['id']}/").status_code == 204
    assert b"".join(client.get(first["link"]).streaming_content) == PDF
    assert hand_in(student, url).status_code == 200
    assert student.delete(f"{url}files/{first['id']}/").status_code == 409  # handed in
    pk = trainer.get("/api/v1/submissions/").json()["results"][0]["id"]
    found = trainer.get(f"/api/v1/submissions/{pk}/").json()["files"]
    assert [f["file_name"] for f in found] == ["work.pdf"]
    other = make_student()
    other.delete(f"{url}files/{first['id']}/")
    assert len(list(media_files.rglob("submissions/*"))) == 1


def test_who_may_do_what(student, trainer, api_for, academy, world, make_assignment, make_course):
    url = make_assignment()
    body = {"subject": str(world.subject.public_id), "title": "x"}
    assert student.post("/api/v1/assignments/", body, format="json").status_code == 403
    assert student.get("/api/v1/submissions/").status_code == 403
    assert trainer.get(url).status_code == 403  # not enrolled
    assert api_for(academy, "student").get(url).status_code == 403
    stranger = api_for(academy, "trainer")
    assert stranger.post("/api/v1/assignments/", body, format="json").status_code == 409
    assert stranger.get("/api/v1/assignments/").json()["count"] == 0


def test_hidden_and_started_assignments(student, trainer, world, make_assignment, tenant):
    url = make_assignment()
    pk = url.split("/")[-2]
    edit = f"/api/v1/assignments/{pk}/"
    hand_in(student, url)
    assert trainer.delete(edit).status_code == 409
    subject = f"/api/v1/subjects/{world.subject.public_id}/"
    assert trainer.delete(subject).status_code == 409
    assert trainer.patch(edit, {"is_published": False}, format="json").status_code == 200
    assert student.get(url).status_code == 404 and my_list(student, world) == []


def test_other_academies_see_nothing(
    student, world, make_assignment, make_academy, api_for, tenant
):
    url = make_assignment()
    hand_in(student, url)
    two = make_academy(2)
    other, pk = api_for(two), url.split("/")[-2]
    with tenant(world.academy):
        done = Submission.objects.get().public_id
    assert other.get("/api/v1/assignments/").json()["count"] == 0
    assert other.get("/api/v1/submissions/").json()["count"] == 0
    for what in (f"assignments/{pk}", f"submissions/{done}"):
        assert other.get(f"/api/v1/{what}/").status_code == 404
    body = {"title": "Mine now"}
    assert other.patch(f"/api/v1/assignments/{pk}/", body, format="json").status_code == 404
    assert other.delete(f"/api/v1/assignments/{pk}/").status_code == 404
    grade = f"/api/v1/submissions/{done}/grade/"
    assert other.post(grade, {"marks": 1}, format="json").status_code == 404
    assert api_for(two, "student").get(url).status_code == 404
    with tenant(two):
        assert not Assignment.objects.exists() and not Submission.objects.exists()


def test_queries_do_not_grow(student, make_student, trainer, world, make_assignment):
    hand_in(student, make_assignment("First"))
    urls = [
        (student, f"{course_url(world)}assignments/"),
        (student, f"{course_url(world)}marks/"),
        (trainer, "/api/v1/assignments/"),
        (trainer, "/api/v1/submissions/"),
    ]

    def measure():
        counts = []
        for client, url in urls:
            with CaptureQueriesContext(connection) as ctx:
                assert client.get(url).status_code == 200
            counts.append(len(ctx))
        return counts

    measure()
    few = measure()
    for n in range(5):
        url = make_assignment(f"More {n}")
        hand_in(student, url)
        hand_in(make_student(), url)
    assert measure() == few
