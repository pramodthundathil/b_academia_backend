# ruff: noqa: F401, F811 - fixtures from the other test files
"""Who is told about exams, assignments, requests, fees and certificates."""

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from courses.models import CourseTrainer
from enrollments.models import Enrollment
from exams.tasks import process_exam_schedule
from notifications.models import Notification
from notifications.tasks import send_notification_emails
from tests.test_api_assignments import hand_in, make_assignment
from tests.test_api_exams import (
    MANY,
    SINGLE,
    answer,
    begin,
    make_exam,
    post,
    ready,
    time_passes,
)


@pytest.fixture
def commit(django_capture_on_commit_callbacks):
    return lambda: django_capture_on_commit_callbacks(execute=True)


def bell(client):
    """Without the one about being enrolled, which every student here starts with."""
    found = client.get("/api/v1/notifications/").json()["results"]
    return [n for n in found if not n["title"].startswith("You are enrolled")]


def titles(client):
    return [n["title"] for n in bell(client)]


def mails(mailoutbox, client):
    return [m for m in mailoutbox if m.to == [client.member.user.email]]


def subjects(mailoutbox, client):
    return [m.subject for m in mails(mailoutbox, client)]


# --- assignments ---------------------------------------------------------------------
def test_assignment_from_hand_in_to_marks(
    student,
    trainer,
    api,
    make_assignment,
    mailoutbox,
    commit,
):
    url = make_assignment()
    mailoutbox.clear()
    with commit():
        student.put(url, {"text": "<p>Half</p>"}, format="json")
    assert mailoutbox == []  # a draft is private
    with commit():
        assert hand_in(student, url).status_code == 200
    assert titles(student) == subjects(mailoutbox, student) == ["Assignment submitted: Essay"]
    assert titles(trainer) == subjects(mailoutbox, trainer) == ["Assignment to mark: Essay"]
    # The academy sees it in the app. The trainer has the email.
    assert titles(api) == ["Assignment to mark: Essay"] and mails(mailoutbox, api) == []

    pk = trainer.get("/api/v1/submissions/").json()["results"][0]["id"]
    assert bell(trainer)[0]["link"].endswith(f"/submissions/{pk}")
    assert f"http://testserver{bell(trainer)[0]['link']}" in mails(mailoutbox, trainer)[0].body
    with commit():
        post(trainer, f"submissions/{pk}/send-back", {"feedback": "Add more"})
    assert titles(student)[0] == "Assignment sent back: Essay"
    assert "Add more" in mails(mailoutbox, student)[-1].body
    with commit():
        hand_in(student, url)
    assert "again" in bell(trainer)[0]["body"]

    mailoutbox.clear()
    for _ in range(2):  # pressing Save twice tells them once
        with commit():
            assert post(trainer, f"submissions/{pk}/grade", {"marks": "15.5"}).status_code == 200
    assert subjects(mailoutbox, student) == ["Assignment marked: Essay"]
    assert "15.5 of 20" in mailoutbox[0].body
    with commit():
        post(trainer, f"submissions/{pk}/grade", {"marks": "16"})
    assert subjects(mailoutbox, student)[-1] == "Marks updated: Essay"


def test_who_is_told(
    student, trainer, api, api_for, academy, make_academy, make_member, make_assignment,
    tenant, mailoutbox, commit,
):  # fmt: skip
    outsiders = [api_for(academy, "trainer"), api_for(academy, "staff"), api_for(make_academy(2))]
    with tenant(academy):
        away = make_member(academy, "trainer", status="suspended")
        CourseTrainer.objects.create(
            academy=academy, course=student.enrollment.course, trainer=away
        )
    url = make_assignment()
    mailoutbox.clear()
    with commit():
        hand_in(student, url)
    assert [titles(x) for x in outsiders] == [[], [], []]
    told = {m.to[0] for m in mailoutbox}
    assert told == {student.member.user.email, trainer.member.user.email}


def test_academy_is_emailed_when_nobody_teaches(
    student,
    trainer,
    api,
    academy,
    make_assignment,
    tenant,
    mailoutbox,
    commit,
):
    url = make_assignment()
    with tenant(academy):
        CourseTrainer.objects.all().delete()
    with commit():
        hand_in(student, url)
    assert subjects(mailoutbox, api) == ["Assignment to mark: Essay"]
    assert mails(mailoutbox, trainer) == [] and titles(trainer) == []


# --- exams ------------------------------------------------------------------------------
def test_exam_submitted_and_marked(ready, trainer, api, make_exam, mailoutbox, commit):
    url = begin(ready, make_exam())
    answer(ready, url)
    with commit():
        post(ready, url[8:-1] + "/submit")
        post(ready, url[8:-1] + "/submit")  # twice is still once
    assert titles(ready) == subjects(mailoutbox, ready) == ["Exam submitted: Final"]
    assert titles(trainer) == subjects(mailoutbox, trainer) == ["Exam to mark: Final"]
    assert titles(api) == ["Exam to mark: Final"]
    pk = trainer.get("/api/v1/attempts/?status=submitted").json()["results"][0]["id"]
    sheet = trainer.get(f"/api/v1/attempts/{pk}/").json()["questions"]
    with commit():
        body = {"answers": [{"question": sheet[2]["id"], "marks": "2"}]}
        assert post(trainer, f"attempts/{pk}/mark", body).status_code == 200
    assert titles(ready)[0] == "Exam result: Final" and "100%" in bell(ready)[0]["body"]
    assert len(mails(mailoutbox, ready)) == 2


def test_exam_marked_by_itself(ready, trainer, make_exam, mailoutbox, commit):
    url = begin(ready, make_exam(questions=(SINGLE, MANY)))
    answer(ready, url)
    with commit():
        post(ready, url[8:-1] + "/submit")
    assert titles(ready) == ["Exam result: Final"]
    assert subjects(mailoutbox, trainer) == ["Exam submitted: Final"]
    assert "marked automatically" in mails(mailoutbox, trainer)[0].body


def test_exam_time_from_booking_to_result(
    ready,
    trainer,
    make_exam,
    mailoutbox,
    commit,
):
    pk = make_exam(needs_approval=True, questions=(SINGLE, MANY))
    ask = f"learn/exams/{pk}/request"
    body = {"wanted_at": (timezone.now() + timedelta(hours=5)).isoformat()}
    with commit():
        assert post(ready, ask, body).status_code == 204
    assert titles(ready) == subjects(mailoutbox, ready) == ["Exam time approved: Final"]
    assert subjects(mailoutbox, trainer) == ["Exam booked: Final"]

    # Turned down, although it was a first request.
    row = trainer.get("/api/v1/attempts/").json()["results"][0]["id"]
    with commit():
        post(trainer, f"attempts/{row}/decide", {"approve": False, "reply": "Busy"})
    assert titles(ready)[0] == subjects(mailoutbox, ready)[-1] == "Exam time declined: Final"

    # Missed, asked again, agreed to, and taken: each step is told, also after the miss.
    with commit():
        post(ready, ask, body)
    time_passes(hours=6)
    with commit():
        assert process_exam_schedule()["missed"] == 1
    assert titles(ready)[0] == subjects(mailoutbox, ready)[-1] == "Exam missed: Final"
    mailoutbox.clear()
    with commit():
        assert post(ready, ask, {**body, "note": "I was ill"}).status_code == 204
    assert subjects(mailoutbox, ready) == ["Exam time requested: Final"]
    asked = "Exam request to approve: Final"
    assert titles(trainer)[0] == subjects(mailoutbox, trainer)[0] == asked
    assert "I was ill" in mails(mailoutbox, trainer)[0].body
    row = trainer.get("/api/v1/attempts/?status=requested").json()["results"][0]["id"]
    with commit():
        assert post(trainer, f"attempts/{row}/decide", {"approve": True}).status_code == 204
    assert titles(ready)[0] == subjects(mailoutbox, ready)[-1] == "Exam time approved: Final"
    time_passes(hours=5, minutes=5)
    url = begin(ready, pk)
    with commit():
        post(ready, url[8:-1] + "/submit")
    assert titles(ready)[0] == "Exam result: Final"
    assert subjects(mailoutbox, ready)[-1] == "Exam completed: Final"


# --- fees, access and certificates ------------------------------------------------------
def test_fees_and_access(
    api, api_for, academy, make_course, make_member, tenant, mailoutbox, commit
):
    member = make_member(academy, "student")
    student = api_for(academy, member)
    course = make_course(academy, name="Monthly", type="monthly", price=500)
    with tenant(academy):
        plan = course.plans.get().public_id
    body = {
        "student": str(member.public_id),
        "course": str(course.public_id),
        "plan": str(plan),
        "method": "upi",
        "reference": "R-1",
    }
    with commit():
        r = post(api, "enrollments", body)
        assert r.status_code == 201, r.json()
    pk = r.json()["id"]
    assert titles(student) == subjects(mailoutbox, student) == ["Payment received: Violin"]
    assert "INR 500.00" in mailoutbox[-1].body and "reference R-1" in mailoutbox[-1].body
    with commit():
        r = post(api, f"enrollments/{pk}/renew", {"method": "cash", "reference": "R-2"})
        assert r.status_code == 200, r.json()
    assert "reference R-2" in mails(mailoutbox, student)[-1].body
    with commit():
        r = post(api, f"enrollments/{pk}/extend", {"days": 5, "reason": "Ill"})
        assert r.status_code == 200
    assert titles(student)[0] == "Access extended: Violin"

    # The course is gone, but its enrolment can still be extended.
    assert api.delete(f"/api/v1/courses/{course.public_id}/").status_code == 204
    with commit():
        r = post(api, f"enrollments/{pk}/extend", {"days": 5, "reason": "Ill"})
        assert r.status_code == 200
    assert len(mails(mailoutbox, student)) == 4


def test_unpaid_enrolments_can_be_listed(api, student, make_student, academy, tenant):
    make_student()
    with tenant(academy):
        Enrollment.objects.filter(pk=student.enrollment.pk).update(payment_status="pending")
    rows = api.get("/api/v1/enrollments/?show=unpaid").json()["results"]
    assert [r["id"] for r in rows] == [str(student.enrollment.public_id)]


def test_certificate_issued(student, api, mailoutbox, commit):
    with commit():
        r = post(api, f"scorecards/{student.enrollment.public_id}/issue")
        assert r.status_code in (200, 201, 204), r.content
    assert titles(student) == subjects(mailoutbox, student) == ["Certificate issued: Violin"]


def test_the_academy_sees_who_teaches(
    ready,
    make_student,
    api,
    trainer,
    academy,
    world,
    make_member,
    make_assignment,
    make_exam,
    tenant,
):
    name = trainer.member.user.full_name
    url, pk = make_assignment(), make_exam()
    hand_in(ready, url)
    post(ready, begin(ready, pk)[8:-1] + "/submit")
    assert f"Trainer: {name}" in bell(api)[0]["body"]
    assert "Trainer:" not in bell(trainer)[0]["body"]
    urls = ["submissions", "attempts", "enrollments", "courses"]

    def measure():
        counts = []
        for what in urls:
            with CaptureQueriesContext(connection) as ctx:
                rows = api.get(f"/api/v1/{what}/").json()["results"]
            assert all(name in r["trainer_names"] for r in rows) and rows
            counts.append(len(ctx))
        return counts

    measure()
    few = measure()
    for _ in range(4):
        hand_in(make_student(), url)
        with tenant(academy):
            CourseTrainer.objects.create(
                academy=academy, course=world.course, trainer=make_member(academy, "trainer")
            )
    assert measure() == few


# --- sending ----------------------------------------------------------------------------
def test_a_retried_task_sends_once(student, make_assignment, mailoutbox, commit):
    url = make_assignment()
    with commit():
        hand_in(student, url)
    sent = len(mailoutbox)
    ids = list(Notification.objects.all_tenants().values_list("pk", flat=True))
    unsent = Notification.objects.all_tenants().filter(emailed_at=None).count()
    send_notification_emails(ids, "Open")
    assert len(mailoutbox) == sent + unsent
    send_notification_emails(ids, "Open")
    assert len(mailoutbox) == sent + unsent


def test_handing_in_costs_the_same_with_more_staff(
    student,
    make_member,
    academy,
    make_assignment,
    tenant,
):
    def cost(url):
        with CaptureQueriesContext(connection) as ctx:
            assert hand_in(student, url).status_code == 200
        return len(ctx)

    first, second, third = (make_assignment(f"A{n}") for n in range(3))
    cost(first)
    few = cost(second)
    for _ in range(5):
        member = make_member(academy, "trainer")
        with tenant(academy):
            CourseTrainer.objects.create(
                academy=academy, course=student.enrollment.course, trainer=member
            )
    assert cost(third) == few
