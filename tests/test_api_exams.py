from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from common.richtext import clean
from courses.models import Lesson
from exams.models import Answer, Attempt, Exam, Question
from tests.test_api_progress import course_url, finish

SINGLE = {"kind": "single", "options": ["3", "4"], "correct": [1], "negative_marks": "0.5"}
MANY = {"kind": "multiple", "options": ["2", "3", "4"], "correct": [0, 1]}
WRITTEN = {"kind": "text"}


def post(client, url, body=None):
    return client.post(f"/api/v1/{url}/", body or {}, format="json")


@pytest.fixture
def api(api_for, academy):
    return api_for(academy)


@pytest.fixture
def make_exam(api, world):
    """Covers both lessons. Four marks, two of them for a written answer."""

    def make(
        questions=(SINGLE, MANY, {**WRITTEN, "marks": 2}), publish=True, lessons=None, **extra
    ):
        body = {
            "course": str(world.course.public_id),
            "lessons": [str(x.public_id) for x in lessons or world.lessons],
            "title": "Final",
            **extra,
        }
        r = post(api, "exams", body)
        assert r.status_code == 201, r.json()
        pk = r.json()["id"]
        for q in questions:
            body = {"exam": pk, "prompt": "<p>Why?</p>", "marks": 1, **q}
            assert post(api, "questions", body).status_code == 201
        if publish:
            assert post(api, f"exams/{pk}/publish").status_code == 200
        return pk

    return make


@pytest.fixture
def ready(student, world):
    """A student who has completed both lessons."""
    for video in world.videos:
        finish(student, video)
    return student


def status(client, pk):
    return client.get(f"/api/v1/learn/exams/{pk}/").json()


def begin(client, pk):
    r = post(client, f"learn/exams/{pk}/start")
    assert r.status_code == 200, r.json()
    return f"/api/v1/learn/attempts/{r.json()['id']}/"


def answer(client, url, right=True, text="<p>Because</p>"):
    ids = [q["id"] for q in client.get(url).json()["questions"]]
    chosen = [[1], [0, 1]] if right else [[0], [0]]
    rows = [{"question": ids[0], "chosen": chosen[0]}, {"question": ids[1], "chosen": chosen[1]}]
    if len(ids) > 2:
        rows.append({"question": ids[2], "text": text})
    return client.put(url, {"answers": rows}, format="json")


def time_passes(**by):
    for a in Attempt.objects.all_tenants():
        for field in ("started_at", "ends_at", "opens_at", "closes_at"):
            if value := getattr(a, field):
                setattr(a, field, value - timedelta(**by))
        a.save()


# --- when it opens -----------------------------------------------------------------------
def test_opens_only_when_every_lesson_is_complete(student, world, make_exam):
    pk = make_exam()
    seen = status(student, pk)
    assert seen["state"] == "locked" and not seen["can_start"]
    assert [x["title"] for x in seen["missing"]] == ["Lesson 1", "Lesson 2"]
    r = post(student, f"learn/exams/{pk}/start")
    assert r.status_code == 409 and "Lesson 2" in r.json()["error"]["message"]
    finish(student, world.videos[0])
    assert [x["title"] for x in status(student, pk)["missing"]] == ["Lesson 2"]
    assert post(student, f"learn/exams/{pk}/start").status_code == 409
    finish(student, world.videos[1])
    assert status(student, pk)["state"] == "open"
    begin(student, pk)
    assert status(student, pk)["state"] == "in_progress"


def test_one_lesson_is_enough_when_it_covers_one(student, world, make_exam):
    pk = make_exam(lessons=world.lessons[:1])
    finish(student, world.videos[0])
    assert status(student, pk)["can_start"]


def test_stays_shut_when_its_lessons_are_hidden(ready, world, make_exam, tenant):
    pk = make_exam()
    with tenant(world.academy):
        Lesson.objects.filter(title="Lesson 2").update(is_published=False)
    assert status(ready, pk)["state"] == "open"  # the other lesson still counts
    with tenant(world.academy):
        Lesson.objects.update(is_published=False)
    assert status(ready, pk)["state"] == "locked"


def test_drafts_are_hidden(ready, api, world, make_exam):
    pk = make_exam(questions=(), publish=False)
    assert post(api, f"exams/{pk}/publish").status_code == 409  # no questions
    assert ready.get(f"/api/v1/learn/exams/{pk}/").status_code == 404
    assert ready.get(f"{course_url(world)}exams/").json()["count"] == 0
    assert post(ready, f"learn/exams/{pk}/start").status_code == 404


# --- taking it --------------------------------------------------------------------------
def test_take_mark_and_see_the_result(ready, api, make_exam, world):
    pk = make_exam()
    url = begin(ready, pk)
    assert begin(ready, pk) == url  # opening it again carries on
    paper = ready.get(url).json()
    assert len(paper["questions"]) == 3 and 3500 < paper["seconds_left"] <= 3600
    assert all("correct" not in q and "got" not in q for q in paper["questions"])
    assert answer(ready, url).status_code == 204
    assert ready.get(url).json()["questions"][0]["chosen"] == [1]  # saved
    assert post(ready, url[8:-1] + "/submit").json()["status"] == "submitted"
    assert ready.put(url, {"answers": []}, format="json").status_code == 409
    waiting = ready.get(url).json()
    assert waiting["score"] is None and waiting["questions"] == []
    assert status(ready, pk)["state"] == "awaiting"

    row = api.get("/api/v1/attempts/?status=submitted").json()["results"][0]
    sheet = api.get(f"/api/v1/attempts/{row['id']}/").json()["questions"]
    assert [q["got"] for q in sheet] == ["1.00", "1.00", None] and sheet[0]["correct"] == [1]
    mark = f"attempts/{row['id']}/mark"
    item = {"question": sheet[2]["id"], "marks": "3"}
    assert post(api, mark, {"answers": [item]}).status_code == 409  # over the most
    wrong = {"question": sheet[0]["id"], "marks": "1"}
    assert post(api, mark, {"answers": [wrong]}).status_code == 409
    item |= {"marks": "1.5", "comment": "Nearly"}
    r = post(api, mark, {"answers": [item]}).json()
    assert (r["status"], r["score"], r["percent"], r["passed"]) == ("marked", "3.50", 87, True)
    seen = status(ready, pk)
    assert seen["state"] == "finished" and seen["best"]["score"] == "3.50"
    result = ready.get(url).json()["questions"]
    assert result[2]["comment"] == "Nearly" and "correct" not in result[0]
    card = ready.get(f"{course_url(world)}marks/").json()["exams"]
    assert card[0]["result"]["percent"] == 87


def test_choices_are_marked_at_once(ready, make_exam):
    pk = make_exam(questions=(SINGLE, MANY), max_attempts=2)
    url = begin(ready, pk)
    answer(ready, url, right=False)
    assert post(ready, url[8:-1] + "/submit").json()["status"] == "marked"
    assert ready.get(url).json()["score"] == "0.00"  # 0.5 off, but never below zero
    assert status(ready, pk)["state"] == "open"  # one try left
    again = begin(ready, pk)
    answer(ready, again)
    post(ready, again[8:-1] + "/submit")
    seen = status(ready, pk)
    assert seen["state"] == "finished" and seen["best"]["percent"] == 100 and seen["used"] == 2
    assert post(ready, f"learn/exams/{pk}/start").status_code == 409


def test_time_runs_out(ready, make_exam, api):
    pk = make_exam(duration_minutes=10)
    url = begin(ready, pk)
    answer(ready, url)
    time_passes(minutes=11)
    assert ready.put(url, {"answers": []}, format="json").status_code == 409
    assert status(ready, pk)["state"] == "awaiting"  # what was saved is handed in
    with_marks = Answer.objects.all_tenants().filter(marks=1).count()
    assert with_marks == 2
    assert api.get("/api/v1/attempts/").json()["results"][0]["status"] == "submitted"


def test_unanswered_written_questions_need_no_marking(ready, make_exam):
    pk = make_exam()
    url = begin(ready, pk)
    answer(ready, url, text="<p>&nbsp;</p>")
    assert post(ready, url[8:-1] + "/submit").json()["status"] == "marked"
    assert ready.get(url).json()["score"] == "2.00"


def test_files_in_answers(ready, api, make_exam, settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    url = begin(ready, make_exam())
    ids = [q["id"] for q in ready.get(url).json()["questions"]]
    pdf = lambda: SimpleUploadedFile("a.pdf", b"%PDF-1")  # noqa: E731
    assert ready.post(f"{url}files/", {"question": ids[0], "file": pdf()}).status_code == 409
    made = ready.post(f"{url}files/", {"question": ids[2], "file": pdf()})
    assert made.status_code == 201
    assert post(ready, url[8:-1] + "/submit").json()["status"] == "submitted"  # needs marking
    assert ready.delete(f"{url}files/{made.json()['id']}/").status_code == 409


def test_nobody_reaches_another_students_paper(ready, make_student, make_exam):
    url = begin(ready, make_exam())
    other = make_student()
    assert other.get(url).status_code == 404
    assert other.put(url, {"answers": []}, format="json").status_code == 404
    assert post(other, url[8:-1] + "/submit").status_code == 404


def test_answers_to_other_questions_are_refused(ready, make_exam, tenant, world):
    pk = make_exam()
    make_exam(title="Other")
    url = begin(ready, pk)
    with tenant(world.academy):
        q = Question.objects.filter(exam__title="Other").first()
    body = {"answers": [{"question": str(q.public_id), "chosen": [0]}]}
    assert ready.put(url, body, format="json").status_code == 409


# --- asking for a time ---------------------------------------------------------------------
def test_ask_for_a_time(ready, trainer, make_exam):
    pk = make_exam(needs_approval=True)
    assert status(ready, pk)["state"] == "request"
    assert post(ready, f"learn/exams/{pk}/start").status_code == 409
    ask = f"learn/exams/{pk}/request"
    past = {"wanted_at": (timezone.now() - timedelta(hours=1)).isoformat()}
    assert post(ready, ask, past).status_code == 409
    body = {"wanted_at": (timezone.now() + timedelta(hours=5)).isoformat(), "note": "Please"}
    assert post(ready, ask, body).status_code == 204
    assert status(ready, pk)["state"] == "requested"
    assert post(ready, ask, body).status_code == 409  # one at a time
    row = trainer.get("/api/v1/attempts/?status=requested").json()["results"][0]
    decide = f"attempts/{row['id']}/decide"
    assert post(trainer, decide, {"approve": False}).status_code == 400  # say why
    assert post(trainer, decide, {"approve": False, "reply": "Busy"}).status_code == 204
    seen = status(ready, pk)
    assert seen["state"] == "declined" and seen["attempt"]["reply"] == "Busy"
    assert post(ready, ask, body).status_code == 204
    assert post(trainer, decide, {"approve": True}).status_code == 204
    assert status(ready, pk)["state"] == "scheduled"
    assert post(ready, f"learn/exams/{pk}/start").status_code == 409  # too early
    time_passes(hours=6)
    assert status(ready, pk)["state"] == "ready"
    time_passes(hours=2)
    assert status(ready, pk)["state"] == "missed"
    assert post(ready, f"learn/exams/{pk}/start").status_code == 409
    assert post(ready, ask, body).status_code == 204
    assert post(trainer, decide, {"approve": True}).status_code == 204
    time_passes(hours=5)
    begin(ready, pk)
    assert post(trainer, decide, {"approve": False, "reply": "x"}).status_code == 409


def test_take_a_request_back(ready, make_exam):
    pk = make_exam(needs_approval=True)
    body = {"wanted_at": (timezone.now() + timedelta(hours=5)).isoformat()}
    post(ready, f"learn/exams/{pk}/request", body)
    assert ready.delete(f"/api/v1/learn/exams/{pk}/request/").status_code == 204
    assert status(ready, pk)["state"] == "request"


# --- building it --------------------------------------------------------------------------
def test_questions_are_checked(api, make_exam):
    pk = make_exam(questions=(), publish=False)
    good = {"exam": pk, "prompt": "<p>2+2</p>", "marks": 1, **SINGLE}
    for bad in (
        {"prompt": "<p> </p>"},
        {"options": ["4"]},
        {"options": ["4", "4"]},
        {"correct": []},
        {"correct": [7]},
        {"correct": [0, 1]},
        {"marks": 0},
    ):
        assert post(api, "questions", {**good, **bad}).status_code == 400, bad
    first, second = (post(api, "questions", good).json()["id"] for _ in range(2))
    assert post(api, f"questions/{second}/move", {"direction": "up"}).status_code == 204
    rows = api.get(f"/api/v1/exams/{pk}/").json()
    assert [q["id"] for q in rows["questions"]] == [second, first]
    assert (rows["questions_count"], rows["total_marks"]) == (2, "2.00")


def test_questions_are_fixed_once_taken(ready, api, make_exam):
    pk = make_exam()
    begin(ready, pk)
    q = api.get(f"/api/v1/exams/{pk}/").json()["questions"][0]["id"]
    assert api.patch(f"/api/v1/questions/{q}/", {"marks": 9}, format="json").status_code == 409
    assert api.delete(f"/api/v1/questions/{q}/").status_code == 409
    assert post(api, "questions", {"exam": pk, "prompt": "x", **WRITTEN}).status_code == 409
    assert api.delete(f"/api/v1/exams/{pk}/").status_code == 409


def test_lessons_must_be_in_the_course(api, world, academy, make_course, tenant):
    from courses.models import Subject
    from courses.services import add_item

    with tenant(academy):
        other = add_item(Subject, make_course(academy, "Other"), title="S")
        lesson = add_item(Lesson, other, title="L")
    body = {"course": str(world.course.public_id), "title": "x"}
    assert post(api, "exams", {**body, "lessons": []}).status_code == 400
    r = post(api, "exams", {**body, "lessons": [str(lesson.public_id)]})
    assert r.status_code == 409


def test_who_may_do_what(student, trainer, api_for, academy, world, make_exam):
    pk = make_exam()
    assert student.get(f"/api/v1/exams/{pk}/").status_code == 403
    assert student.get("/api/v1/attempts/").status_code == 403
    assert trainer.get(f"/api/v1/exams/{pk}/").status_code == 200
    assert post(trainer, f"exams/{pk}/unpublish").status_code == 403  # docs/04
    assert api_for(academy, "trainer").get(f"/api/v1/exams/{pk}/").status_code == 404
    assert api_for(academy, "student").get(f"/api/v1/learn/exams/{pk}/").status_code == 403


def test_other_academies_see_nothing(ready, world, make_exam, make_academy, api_for, tenant):
    pk = make_exam()
    url = begin(ready, pk)
    attempt = url.split("/")[-2]
    two = make_academy(2)
    other = api_for(two)
    with tenant(world.academy):
        q = Question.objects.first().public_id
    assert other.get("/api/v1/exams/").json()["count"] == 0
    assert other.get("/api/v1/attempts/").json()["count"] == 0
    for what in (f"exams/{pk}", f"attempts/{attempt}"):
        assert other.get(f"/api/v1/{what}/").status_code == 404
    for what in (f"exams/{pk}", f"questions/{q}"):
        assert other.patch(f"/api/v1/{what}/", {"title": "x"}, format="json").status_code == 404
        assert other.delete(f"/api/v1/{what}/").status_code == 404
    body = {"exam": pk, "prompt": "x", **WRITTEN}
    assert post(other, "questions", body).status_code == 400
    assert api_for(two, "student").get(f"/api/v1/learn/exams/{pk}/").status_code == 404
    with tenant(two):
        for model in (Exam, Question, Attempt, Answer):
            assert not model.objects.exists()


def test_queries_do_not_grow(ready, trainer, world, make_exam):
    post(ready, begin(ready, make_exam())[8:-1] + "/submit")
    urls = [
        (ready, f"{course_url(world)}exams/"),
        (ready, f"{course_url(world)}marks/"),
        (trainer, "/api/v1/exams/"),
        (trainer, "/api/v1/attempts/"),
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
        pk = make_exam(title=f"Exam {n}")
        post(ready, begin(ready, pk)[8:-1] + "/submit")
    assert measure() == few
    exams = ready.get(f"{course_url(world)}exams/").json()["results"]
    assert Decimal(exams[0]["total_marks"]) == 4 and exams[0]["questions_count"] == 3


# --- formatted text ---------------------------------------------------------------------
def test_descriptions_keep_formatting_and_lose_scripts(trainer, world):
    url = f"/api/v1/topics/{world.topics[0].public_id}/"
    html = '<h2>Hi</h2><p onclick="x()">a <strong>b</strong></p><script>x()</script>'
    r = trainer.patch(url, {"description": html}, format="json").json()
    assert r["description"] == "<h2>Hi</h2><p>a <strong>b</strong></p>"


def test_clean():
    assert "javascript" not in clean('<a href="javascript:x()">a</a>')
    assert clean('<p style="position:fixed;text-align:center">a</p>') == (
        '<p style="text-align:center">a</p>'
    )
    assert "iframe" not in clean('<p>a</p><iframe src="https://x"></iframe>')
    assert clean("<p>&nbsp;</p>") == ""
