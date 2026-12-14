from datetime import timedelta
from importlib import import_module

import pytest
from django.apps import apps
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from assignments.models import Assignment, Submission
from certificates.models import Certificate
from common.models import AuditLog
from courses.models import Course
from enrollments.models import Enrollment
from exams.grades import grade_of
from exams.models import Attempt, Exam
from rbac.models import Role
from tests.test_api_progress import finish


def mine(student, part=""):
    return f"/api/v1/learn/scorecards/{student.enrollment.public_id}/{part}"


def theirs(student, part=""):
    return f"/api/v1/scorecards/{student.enrollment.public_id}/{part}"


def test_student_downloads_only_after_the_academy_issues(student, api, world):
    finish(student, world.videos[0])
    card = student.get(mine(student)).json()
    assert (card["percent"], card["certificate"]) == (50, None)
    assert card["exams"] == [] and card["assignments"] == []
    assert student.get(mine(student, "certificate/")).status_code == 404

    assert api.post(theirs(student, "issue/")).status_code == 204
    assert student.get(mine(student)).json()["certificate"]["number"].startswith("CERT-")
    paper = student.get(mine(student, "certificate/")).json()
    assert paper["student_name"] == student.member.user.full_name
    assert (paper["course_title"], paper["academy"]) == ("Violin", "Bright Minds 1")
    assert api.post(theirs(student, "issue/")).status_code == 409
    assert AuditLog.objects.filter(action="certificate.issued").count() == 1


def test_names_stay_as_they_were(student, api, world):
    api.post(theirs(student, "issue/"))
    Course.objects.all_tenants().update(title="Cello")
    assert student.get(mine(student, "certificate/")).json()["course_title"] == "Violin"


def test_trainer_sees_own_courses_but_cannot_issue(student, trainer, api, api_for, academy):
    assert trainer.get("/api/v1/scorecards/").json()["count"] == 1
    assert trainer.get(theirs(student)).status_code == 200
    other = api_for(academy, "trainer")
    assert other.get("/api/v1/scorecards/").json()["count"] == 0
    assert other.get(theirs(student)).status_code == 404
    assert trainer.post(theirs(student, "issue/")).status_code == 403
    assert api.post(theirs(student, "issue/")).status_code == 204
    assert trainer.get(theirs(student, "certificate/")).status_code == 200
    body = {"reason": "Mistake"}
    assert trainer.post(theirs(student, "revoke/"), body, format="json").status_code == 403


def test_trainer_reads_the_answers_of_one_student(student, make_student, trainer, world, tenant):
    own = {"academy": world.academy}
    with tenant(world.academy):
        exam = Exam.objects.create(course=world.course, title="Final", **own)
        work = Assignment.objects.create(subject=world.subject, title="Essay", **own)
        for who in (student, make_student()):
            Attempt.objects.create(exam=exam, enrollment=who.enrollment, status="marked", **own)
            Submission.objects.create(
                assignment=work, enrollment=who.enrollment, status="submitted", text="Hi", **own
            )
    for kind in ("attempts", "submissions"):
        url = f"/api/v1/{kind}/?enrollment={student.enrollment.public_id}"
        rows = trainer.get(url).json()["results"]
        assert [r["student"] for r in rows] == [student.member.user.full_name]
        assert trainer.get(f"/api/v1/{kind}/{rows[0]['id']}/").status_code == 200


def test_student_cannot_issue_or_see_others(student, make_student, api):
    other = make_student()
    assert student.post(theirs(student, "issue/")).status_code == 403
    assert student.get("/api/v1/scorecards/").status_code == 403
    api.post(theirs(other, "issue/"))
    assert student.get(mine(other)).status_code == 404
    assert student.get(mine(other, "certificate/")).status_code == 404


def test_taken_back_and_issued_again(student, api):
    body = {"reason": "Wrong student"}
    assert api.post(theirs(student, "revoke/"), body, format="json").status_code == 409
    api.post(theirs(student, "issue/"))
    assert api.post(theirs(student, "revoke/"), {}, format="json").status_code == 400
    assert api.post(theirs(student, "revoke/"), body, format="json").status_code == 204
    assert student.get(mine(student, "certificate/")).status_code == 404
    assert student.get(mine(student)).json()["certificate"] is None
    assert api.post(theirs(student, "issue/")).status_code == 204
    assert Certificate.objects.all_tenants().count() == 2


def test_open_after_access_ends(student, api, world):
    api.post(theirs(student, "issue/"))
    Enrollment.objects.all_tenants().update(
        status="expired", access_expires_at=timezone.now() - timedelta(days=1)
    )
    assert student.get(f"/api/v1/learn/courses/{world.course.public_id}/").status_code == 403
    assert student.get(mine(student)).status_code == 200
    assert student.get(mine(student, "certificate/")).status_code == 200


def test_not_for_courses_without_certificates(student, api):
    Course.objects.all_tenants().update(certificate_enabled=False)
    assert api.post(theirs(student, "issue/")).status_code == 409


def test_only_one_valid_at_a_time(student, api, tenant, academy):
    api.post(theirs(student, "issue/"))
    with tenant(academy):
        c = Certificate.objects.get()
        c.pk, c.public_id, c.number = None, "0" * 32, "CERT-X"
        with pytest.raises(IntegrityError), transaction.atomic():
            c.save()


def test_list_filters(student, make_student, api, world):
    make_student()
    api.post(theirs(student, "issue/"))
    url = f"/api/v1/scorecards/?course={world.course.public_id}"
    assert api.get(url).json()["count"] == 2
    issued = api.get(f"{url}&certificate=issued").json()["results"]
    assert [r["id"] for r in issued] == [str(student.enrollment.public_id)]
    assert api.get(f"{url}&certificate=waiting").json()["count"] == 1


def test_academies_are_apart(student, api, make_academy, api_for, tenant):
    api.post(theirs(student, "issue/"))
    two = make_academy(2)
    other = api_for(two)
    assert other.get("/api/v1/scorecards/").json()["count"] == 0
    for part in ("", "certificate/"):
        assert other.get(theirs(student, part)).status_code == 404
    assert other.post(theirs(student, "issue/")).status_code == 404
    with tenant(two):
        assert not Certificate.objects.exists()


def test_existing_roles_get_the_permissions(academy):
    roles = Role.objects.all_tenants().filter(academy=academy)
    trainer = roles.get(base_type="trainer")
    trainer.permissions.clear()
    import_module("rbac.migrations.0004_certificate_permissions").forwards(apps, None)
    codes = set(trainer.permissions.values_list("codename", flat=True))
    assert codes == {"scorecard.view", "certificate.view", "certificate.issue"}
    import_module("rbac.migrations.0005_only_academy_issues_certificates").forwards(apps, None)
    codes = set(trainer.permissions.values_list("codename", flat=True))
    assert codes == {"scorecard.view", "certificate.view"}
    admin = roles.get(base_type="academy_admin")
    assert admin.permissions.filter(codename="certificate.issue").exists()
    assert not roles.get(base_type="student").permissions.exists()


def test_queries_do_not_grow(student, make_student, trainer, api):
    def measure():
        with CaptureQueriesContext(connection) as ctx:
            assert trainer.get("/api/v1/scorecards/").status_code == 200
        return len(ctx)

    measure()
    few = measure()
    for _ in range(4):
        assert api.post(theirs(make_student(), "issue/")).status_code == 204
    assert measure() == few


# --- marks on the score card
@pytest.fixture
def marked(student, world, tenant):
    """An exam of 20 with 9 (a pass at 40%), one not taken, and assignments marked 15.5 and not."""
    own = {"academy": world.academy}
    with tenant(world.academy):
        exam = Exam.objects.create(course=world.course, title="Final", is_published=True, **own)
        Exam.objects.create(course=world.course, title="Extra", is_published=True, **own)
        for score, status in ((5, "marked"), (9, "marked"), (None, "submitted")):
            Attempt.objects.create(
                exam=exam, enrollment=student.enrollment, status=status, score=score,
                max_score=20, **own,
            )  # fmt: skip
        for title, status, marks in (("Essay", "graded", "15.5"), ("Poem", "returned", "1")):
            work = Assignment.objects.create(
                subject=world.subject, title=title, max_marks=20, **own
            )
            Submission.objects.create(
                assignment=work, enrollment=student.enrollment, status=status, marks=marks, **own
            )
    return student


def test_marks_of_each_exam_and_assignment(marked, api):
    for client, url in ((marked, mine), (api, theirs)):
        card = client.get(url(marked)).json()
        final, extra = card["exams"]
        assert final["score"] == {"marks": 9, "out_of": 20, "percent": 45, "grade": "D"}
        assert (final["status"], extra["status"], extra["score"]) == ("marked", "", None)
        assert card["totals"]["exams"]["grade"] == "F"  # 45% of everything, with no pass mark
        assert card["totals"]["assignments"]["marks"] == 15.5
        whole = {"marks": 24.5, "out_of": 40, "percent": 61.25, "grade": "C"}
        assert card["totals"]["all"] == whole
        rows = client.get(url(marked, "assignments/")).json()["results"]
        assert [(r["title"], r["state"], r["score"] and r["score"]["grade"]) for r in rows] == [
            ("Essay", "graded", "B"),
            ("Poem", "returned", None),
        ]


def test_nothing_marked_yet(student):
    assert set(student.get(mine(student)).json()["totals"].values()) == {None}


def test_assignment_marks_are_private(
    marked, make_student, make_academy, api_for, trainer, academy
):
    other = make_student()
    assert other.get(mine(marked, "assignments/")).status_code == 404
    assert other.get(theirs(marked, "assignments/")).status_code == 403
    assert trainer.get(theirs(marked, "assignments/")).status_code == 200
    assert api_for(academy, "trainer").get(theirs(marked, "assignments/")).status_code == 404
    two = api_for(make_academy(2))
    assert two.get(theirs(marked, "assignments/")).status_code == 404


def test_score_card_queries_do_not_grow(marked, world, tenant):
    def measure():
        with CaptureQueriesContext(connection) as ctx:
            for part in ("", "assignments/"):
                assert marked.get(mine(marked, part)).status_code == 200
        return len(ctx)

    measure()
    few = measure()
    own = {"academy": world.academy}
    with tenant(world.academy):
        for n in range(5):
            exam = Exam.objects.create(course=world.course, title=f"E{n}", is_published=True, **own)
            exam.lessons.set(world.lessons)
            Attempt.objects.create(
                exam=exam, enrollment=marked.enrollment, status="marked", score=5, max_score=10,
                **own,
            )  # fmt: skip
            Assignment.objects.create(subject=world.subject, title=f"A{n}", **own)
    assert measure() == few


@pytest.mark.parametrize(
    ("percent", "passed", "grade"),
    [(90, None, "A+"), (89.99, None, "A"), (50, None, "D"), (49, None, "F"), (45, True, "D"),
     (65, False, "F")],
)  # fmt: skip
def test_grades(percent, passed, grade):
    assert grade_of(percent, passed) == grade
