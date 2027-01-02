"""A trainer's page for the academy, and the audit log it shows."""

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from assignments.models import Assignment, Submission
from common.models import AuditLog
from courses.models import CourseTrainer, Material
from exams.models import Attempt
from live.models import LiveClass
from tests.test_api_student_report import study

PARTS = ("summary/", "courses/", "students/", "audit/")


@pytest.fixture
def coach(academy, api_for, make_course, make_member, tenant):
    """Teaches Algebra, with one student. Biology, with the same student, is someone else's."""
    member = make_member(academy, "trainer")
    client = api_for(academy, member)
    client.pupil = make_member(academy, "student")
    client.one, client.two = make_course(academy, "Algebra"), make_course(academy, "Biology")
    with tenant(academy):
        CourseTrainer.objects.create(academy=academy, course=client.one, trainer=member)
        for course in (client.one, client.two):
            study(academy, course, client.pupil)
        mine = LiveClass.objects.filter(course=client.one)
        now = timezone.now()
        mine.update(host=member.user, started_at=now, ended_at=now + timedelta(minutes=30))
        Material.objects.filter(course=client.one).update(uploaded_by=member.user)
        Attempt.objects.filter(exam__course=client.one, score=80).update(marked_by=member.user)
    client.url = f"/api/v1/trainers/{member.public_id}/"
    return client


def test_numbers_are_of_the_trainers_own_courses(api, coach):
    data = api.get(f"{coach.url}summary/").json()
    assert data["courses"] == {"total": 1, "published": 1}
    assert data["classes"] == {
        "total": 3, "ended": 3, "live": 0, "upcoming": 0, "cancelled": 0, "seconds": 5400,
        "average_attendance": 0.7,
    }  # fmt: skip
    assert data["students"] == {"total": 1, "percent": 50}
    assert data["assignments"] == {"total": 1, "to_mark": 1, "marked_by_trainer": 0}
    assert data["exams"]["total"] == data["exams"]["marked_by_trainer"] == 1
    assert data["exams"]["average"] == 50
    assert data["files"] == {"total": 2, "videos": 2}


def test_lists(api, coach):
    [course] = api.get(f"{coach.url}courses/").json()["results"]
    assert (course["title"], course["students"], course["percent"]) == ("Algebra", 1, 50)
    assert (course["classes_held"], course["to_mark"]) == (3, 1)
    [row] = api.get(f"{coach.url}students/").json()["results"]
    assert (row["course"], row["student"], row["percent"]) == (
        "Algebra", coach.pupil.user.full_name, 50,
    )  # fmt: skip
    assert api.get(f"{coach.url}students/?search=biology").json()["count"] == 0
    assert api.get(f"{coach.url}students/?search=alg&ordering=-active").json()["count"] == 1
    me = coach.member.public_id
    for path, count in (
        (f"live-classes/?host={me}", 3),
        (f"assignments/?trainer={me}", 1),
        (f"exams/?trainer={me}", 1),
        (f"materials/?uploaded_by={me}", 2),
    ):
        assert api.get(f"/api/v1/{path}").json()["count"] == count, path


def test_counts_in_lists_are_not_doubled_by_the_trainer_filter(
    api, coach, academy, make_member, tenant
):
    with tenant(academy):
        other = make_member(academy, "trainer")
        CourseTrainer.objects.create(academy=academy, course=coach.one, trainer=other)
    me = coach.member.public_id
    assert api.get(f"/api/v1/assignments/?trainer={me}").json()["results"][0]["handed_in"] == 1
    assert api.get(f"/api/v1/exams/?trainer={me}").json()["results"][0]["taken"] == 2


def test_progress_of_students_who_chose_subjects(api, coach, tenant, academy):
    from enrollments.models import Enrollment, SubjectAccess

    with tenant(academy):
        e = Enrollment.objects.get(course=coach.one)
        Enrollment.objects.filter(pk=e.pk).update(access_scope="subjects")
        # The subject of `study` is the one they have; another subject must not count.
        subject = coach.one.subjects.get()
        SubjectAccess.objects.create(
            academy=academy, enrollment=e, subject=subject, plan=e.plan, payment_status="paid"
        )
    assert api.get(f"{coach.url}summary/").json()["students"]["percent"] == 50
    assert api.get(f"{coach.url}courses/").json()["results"][0]["percent"] == 50


def test_who_may_look(api_for, academy, make_academy, coach):
    other = api_for(make_academy(2))
    staff, trainer = api_for(academy, "staff"), api_for(academy, "trainer")
    for part in PARTS:
        assert other.get(f"{coach.url}{part}").status_code == 404
        # Staff may see reports and progress, but not trainers.
        assert staff.get(f"{coach.url}{part}").status_code == 403
        assert trainer.get(f"{coach.url}{part}").status_code == 403
        assert coach.get(f"{coach.url}{part}").status_code == 403


def actions(api, coach, query=""):
    rows = api.get(f"{coach.url}audit/{query}").json()["results"]
    return [r["action"] for r in rows]


def test_curriculum_and_assignment_work_is_logged(api, coach, academy, tenant):
    def send(method, path, body=None):
        r = getattr(coach, method)(f"/api/v1/{path}", body, format="json")
        assert r.status_code < 300, r.json()
        return r.json() if r.content else None

    course = str(coach.one.public_id)
    subject = send("post", "subjects/", {"course": course, "title": "Shapes"})
    send("patch", f"subjects/{subject['id']}/", {"title": "Geometry"})
    send("patch", f"subjects/{subject['id']}/", {"title": "Geometry"})  # nothing changed
    lesson = send("post", "lessons/", {"subject": subject["id"], "title": "Circles"})
    work = send("post", "assignments/", {"subject": subject["id"], "title": "Draw", "max_marks": 5})
    send("patch", f"assignments/{work['id']}/", {"max_marks": 8})
    send("delete", f"assignments/{work['id']}/")
    send("post", f"lessons/{lesson['id']}/move/", {"direction": "up"})
    send("delete", f"lessons/{lesson['id']}/")
    assert actions(api, coach) == [
        "lesson.deleted", "lesson.moved", "assignment.deleted", "assignment.updated",
        "assignment.created", "lesson.created", "subject.updated", "subject.created",
    ]  # fmt: skip
    assert actions(api, coach, "?area=assignments") == [
        "assignment.deleted", "assignment.updated", "assignment.created",
    ]  # fmt: skip
    rows = api.get(f"{coach.url}audit/").json()["results"]
    assert rows[3]["changes"] == [{"field": "max_marks", "old": 5, "new": 8}]
    assert rows[6]["changes"] == [{"field": "title", "old": "Shapes", "new": "Geometry"}]
    # What the academy does itself is not the trainer's.
    api.patch(f"/api/v1/subjects/{subject['id']}/", {"title": "Other"}, format="json")
    assert len(actions(api, coach)) == 8


def test_files_and_deleted_classes_are_logged(api, coach, academy, tenant):
    with tenant(academy):
        file = Material.objects.filter(course=coach.one).first()
        lesson = coach.one.subjects.get().lessons.get()
        planned = LiveClass.objects.create(
            academy=academy, course=coach.one, lesson=lesson, title="Extra", room_name="x",
            scheduled_at=timezone.now(), host=coach.member.user,
        )  # fmt: skip
    url = f"/api/v1/materials/{file.public_id}/"
    assert coach.patch(url, {"title": "New"}, format="json").status_code == 200
    assert coach.delete(f"/api/v1/live-classes/{planned.public_id}/").status_code == 204
    assert actions(api, coach) == ["live_class.deleted", "material.updated"]


def test_marking_shows_names_not_numbers(api, coach, academy, tenant):
    with tenant(academy):
        work = Submission.objects.get(assignment__subject__course=coach.one)
    body = {"marks": "7", "feedback": "Good"}
    url = f"/api/v1/submissions/{work.public_id}/grade/"
    assert coach.post(url, body, format="json").status_code == 200
    [row] = api.get(f"{coach.url}audit/").json()["results"]
    assert row["what"] == f"Essay, {coach.pupil.user.full_name}"
    with tenant(academy):
        Assignment.objects.filter(subject__course=coach.one).delete()
    [row] = api.get(f"{coach.url}audit/").json()["results"]
    assert row["what"] == "Deleted work"


def test_query_count_does_not_grow(api, coach, academy, make_course, make_member, tenant):
    user = coach.member.user

    def log(n):
        with tenant(academy):
            for s in Submission.objects.all()[:n]:
                AuditLog.objects.create(
                    academy=academy, actor=user, action="submission.graded", object_label="x",
                    object_type="assignments.submission", object_id=str(s.public_id),
                )  # fmt: skip

    def queries():
        counts = []
        for part in PARTS:
            with CaptureQueriesContext(connection) as found:
                assert api.get(f"{coach.url}{part}").status_code == 200
            counts.append(len(found))
        return counts

    log(1)
    queries()  # fills the permission cache
    before = queries()
    for n in range(3):
        course = make_course(academy, f"Course {n}")
        with tenant(academy):
            CourseTrainer.objects.create(academy=academy, course=course, trainer=coach.member)
            study(academy, course, make_member(academy, "student"))
    log(4)
    assert queries() == before
    assert max(before) <= 22
