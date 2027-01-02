"""A student's page: everything about them, and who may see which part."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from assignments.models import Assignment, Submission
from courses.models import CourseTrainer, Lesson, Material, Subject, Topic
from enrollments.models import Enrollment, Payment, StudentPlan
from enrollments.services import enroll
from exams.models import Attempt, Exam
from live.models import LiveAttendance, LiveClass
from progress.models import MaterialProgress


def study(academy, course, student, pay=True, **plan):
    """Enrol in a course and do some of everything in it."""
    own = {"academy": academy}
    subject = Subject.objects.create(**own, course=course, title="Maths")
    lesson = Lesson.objects.create(**own, subject=subject, title="Sums")
    topic = Topic.objects.create(**own, lesson=lesson, title="Adding")
    fee = StudentPlan.objects.create(
        **own, course=course, name="Full", type="one_time", price=500, **plan
    )
    paid = {"payment_mode": "manual", "method": "cash", "reference": f"R-{course.title}"}
    e = enroll(
        academy,
        actor=student.user,
        student=student,
        course=course,
        plan=fee,
        **(paid if pay else {"payment_mode": "without_payment"}),
    )
    if not pay:
        Enrollment.objects.filter(pk=e.pk).update(payment_status="pending")
    now = timezone.now()
    for n in range(2):
        video = Material.objects.create(
            **own, course=course, topic=topic, kind="recording", title=f"Video {n}",
            file_name="a.mp4", ready=True, is_required=True,
        )  # fmt: skip
        if n == 0:
            MaterialProgress.objects.create(
                **own, enrollment=e, material=video, completed_at=now, watched_seconds=90
            )
    exam = Exam.objects.create(**own, course=course, title="Test", duration_minutes=10)
    for score in (80, 20):
        Attempt.objects.create(
            **own, exam=exam, enrollment=e, status="marked", score=score, max_score=100,
            started_at=now, submitted_at=now,
        )  # fmt: skip
    work = Assignment.objects.create(**own, subject=subject, title="Essay", max_marks=10)
    Submission.objects.create(
        **own, assignment=work, enrollment=e, status="submitted", submitted_at=now
    )
    for n, came in enumerate(["present", "left_early", None]):
        held = LiveClass.objects.create(
            **own, course=course, lesson=lesson, title=f"Class {n}", status="ended",
            scheduled_at=now, ended_at=e.starts_at + timedelta(minutes=n + 1),
            room_name=uuid4().hex,
        )  # fmt: skip
        if came:
            LiveAttendance.objects.create(
                **own, live_class=held, enrollment=e, status=came, joined_at=now,
                last_seen_at=now, duration_seconds=60,
            )  # fmt: skip
    return e


@pytest.fixture
def pupil(academy, make_course, make_member, tenant):
    """A student in two courses, the second not paid yet."""
    student = make_member(academy, "student")
    student.one, student.two = make_course(academy, "Algebra"), make_course(academy, "Biology")
    with tenant(academy):
        study(academy, student.one, student)
        study(academy, student.two, student, pay=False)
    student.url = f"/api/v1/students/{student.public_id}/"
    return student


@pytest.fixture
def teacher(academy, api_for, make_member, tenant, pupil):
    """Teaches only the first course."""
    member = make_member(academy, "trainer")
    with tenant(academy):
        CourseTrainer.objects.create(academy=academy, course=pupil.one, trainer=member)
    return api_for(academy, member)


def test_the_academy_sees_everything(api, pupil):
    data = api.get(f"{pupil.url}summary/").json()
    progress = data["progress"]
    assert (progress["courses"], progress["done"], progress["total"]) == (2, 2, 4)
    assert (progress["percent"], progress["seconds"]) == (50, 180)
    assert data["exams"] == {
        "taken": 4, "marked": 4, "passed": 2, "to_mark": 0, "missed": 0, "average": 50,
    }  # fmt: skip
    assert data["assignments"]["handed_in"] == data["assignments"]["to_mark"] == 2
    assert data["fees"] == {"paid": "500.00", "payments": 1, "due": "500.00", "unpaid": 1}
    # The unpaid course cannot be opened, so the class nobody could join is not counted as missed.
    assert data["attendance"] == {
        "held": 5, "present": 2, "left_early": 2, "missed": 1, "seconds": 240,
    }  # fmt: skip


def test_a_trainer_sees_only_their_courses_and_never_fees(teacher, pupil):
    data = teacher.get(f"{pupil.url}summary/").json()
    assert "fees" not in data
    assert data["progress"]["courses"] == 1 and data["exams"]["taken"] == 2
    assert data["assignments"]["handed_in"] == 1 and data["attendance"]["held"] == 3
    for part in ("courses", "activity", "attendance"):
        rows = teacher.get(f"{pupil.url}{part}/").json()["results"]
        assert rows and {r["course"] for r in rows} == {"Algebra"}
    for path in ("attempts", "submissions", "scorecards"):
        rows = teacher.get(f"/api/v1/{path}/?student={pupil.public_id}").json()["results"]
        assert rows and {r["course"] for r in rows} == {"Algebra"}
    for path in ("payments", "enrollments"):
        assert teacher.get(f"/api/v1/{path}/?student={pupil.public_id}").status_code == 403


def test_fees_stay_hidden_from_a_trainer_whose_role_allows_payments(teacher, pupil):
    from rbac.models import Permission

    role = teacher.member.role
    role.permissions.add(Permission.objects.get(codename="payment.view"))
    role.save()  # the saved permissions are kept by update time
    assert "fees" not in teacher.get(f"{pupil.url}summary/").json()


def test_a_trainer_cannot_open_a_student_they_do_not_teach(api_for, academy, pupil):
    other = api_for(academy, "trainer")
    for part in ("", "summary/", "courses/", "activity/", "attendance/"):
        assert other.get(f"{pupil.url}{part}").status_code == 404


def test_another_academy_sees_nothing(make_academy, api_for, pupil):
    other = api_for(make_academy(2))
    for part in ("summary/", "courses/", "activity/", "attendance/"):
        assert other.get(f"{pupil.url}{part}").status_code == 404
    for path in ("attempts", "submissions", "scorecards", "payments", "enrollments"):
        assert other.get(f"/api/v1/{path}/?student={pupil.public_id}").json()["count"] == 0


def test_parts_need_their_own_permission(api_for, academy, pupil):
    staff = api_for(academy, "staff")  # no exams, assignments or live classes
    assert set(staff.get(f"{pupil.url}summary/").json()) == {"progress", "fees"}
    assert staff.get(f"{pupil.url}attendance/").status_code == 403
    student = api_for(academy, pupil)
    for part in ("summary/", "courses/", "activity/", "attendance/"):
        assert student.get(f"{pupil.url}{part}").status_code == 403


def test_lists_are_of_this_student_and_can_be_filtered(api, academy, make_member, tenant, pupil):
    other = make_member(academy, "student")
    with tenant(academy):
        study(academy, pupil.one, other)
        assert Payment.objects.count() == 2
    payments = api.get(f"/api/v1/payments/?student={pupil.public_id}").json()
    assert [p["reference"] for p in payments["results"]] == ["R-Algebra"]
    for path in ("attempts", "submissions", "scorecards"):
        rows = api.get(f"/api/v1/{path}/?student={pupil.public_id}").json()["results"]
        assert rows and {r["student"] for r in rows} == {pupil.user.full_name}

    url = f"{pupil.url}attendance/"
    # Search and status are about the classes, not about finding the student.
    missed = api.get(f"{url}?status=absent&search=alge").json()["results"]
    assert {r["status"] for r in missed} == {"absent"} and {r["course"] for r in missed} == {
        "Algebra"
    }
    assert api.get(f"{url}?status=present").json()["count"] == 2
    assert api.get(f"{pupil.url}activity/?search=biology").json()["count"] == 1
    assert len(api.get(f"{url}?page_size=2").json()["results"]) == 2
    # The second call of `study` put two more videos in Algebra.
    rows = api.get(f"{pupil.url}courses/").json()["results"]
    assert {(r["course"], r["percent"]) for r in rows} == {("Algebra", 25), ("Biology", 50)}


def test_query_count_does_not_grow(api, academy, make_course, tenant, pupil):
    parts = ("summary/", "courses/", "activity/", "attendance/")

    def queries():
        counts = []
        for part in parts:
            with CaptureQueriesContext(
                connection,
            ) as found:
                assert api.get(f"{pupil.url}{part}").status_code == 200
            counts.append(len(found))
        return counts

    queries()  # fills the permission cache
    before = queries()
    for n in range(4):
        course = make_course(academy, f"Course {n}")
        with tenant(academy):
            study(academy, course, pupil)
    assert queries() == before
    assert max(before) <= 20
