"""The lists across courses: assignments, exams, live classes and books, subject by subject."""

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from assignments.models import Assignment, Submission
from courses import services as courses
from courses.models import Lesson, Material, Subject, Topic
from exams.models import Attempt, Exam
from live.models import LiveClass

LISTS = {
    "assignments": "/api/v1/assignments/",
    "exams": "/api/v1/exams/",
    "live": "/api/v1/live-classes/",
    "books": "/api/v1/materials/",
}


class Shelf:
    """Two subjects of one course, and one of another course, with work in each."""

    def __init__(self, academy, world, other):
        self.academy, self.world = academy, world
        self.physics = world.subject
        self.chemistry = courses.add_item(Subject, world.course, title="Chemistry")
        self.scales = courses.add_item(Subject, other, title="Scales")
        self.lessons = {self.physics.pk: world.lessons[0]}
        for subject in (self.chemistry, self.scales):
            self.lessons[subject.pk] = courses.add_item(Lesson, subject, title="Start")
        self.topics = {
            pk: courses.add_item(Topic, lesson, title="Topic")
            for pk, lesson in self.lessons.items()
        }
        self.n = 0

    def add(self, subject, **extra):
        """One of each kind, in this subject."""
        self.n += 1
        same = {"academy": self.academy, "title": f"Work {self.n}"}
        lesson, course = self.lessons[subject.pk], subject.course
        exam = Exam.objects.create(**same, course=course, is_published=True)
        exam.lessons.add(lesson)
        return {
            "assignments": Assignment.objects.create(**same, subject=subject, **extra),
            "exams": exam,
            "live": LiveClass.objects.create(
                **same, course=course, lesson=lesson, scheduled_at=timezone.now(),
                room_name=f"room-{self.n}",
            ),
            "books": Material.objects.create(
                **same, course=course, topic=self.topics[subject.pk], kind="reference",
                file_name="a.pdf", ready=True,
            ),
        }  # fmt: skip


@pytest.fixture
def shelf(academy, world, make_course, tenant):
    other = make_course(academy, "Piano")
    with tenant(academy):
        shelf = Shelf(academy, world, other)
        # Not added subject by subject, so only the grouping can put them together.
        for subject in (shelf.scales, shelf.chemistry, shelf.physics) * 2:
            shelf.add(subject)
        return shelf


def query(kind, **params):
    return {"group": "subject", **({"view": "pdf"} if kind == "books" else {}), **params}


@pytest.mark.parametrize("kind", LISTS)
def test_pages_keep_each_subject_together(api, shelf, kind):
    rows, sizes = [], []
    for page in (1, 2):
        r = api.get(LISTS[kind], query(kind, page=page, page_size=4)).json()
        assert r["count"] == 6
        sizes.append(len(r["results"]))
        rows += r["results"]
    assert sizes == [4, 2]
    assert len({r["id"] for r in rows}) == 6
    name = "subject" if kind == "books" else "subject_title"
    assert [r[name] for r in rows] == [
        "Scales", "Scales", "Physics", "Physics", "Chemistry", "Chemistry",
    ]  # fmt: skip


@pytest.mark.parametrize("kind", LISTS)
def test_sorting_stays_inside_a_subject(api, shelf, kind):
    r = api.get(LISTS[kind], query(kind, ordering="-title")).json()["results"]
    assert [x["title"] for x in r] == [f"Work {n}" for n in (4, 1, 6, 3, 5, 2)]


@pytest.mark.parametrize("kind", LISTS)
def test_filters_and_numbers_agree(api, shelf, kind):
    summary = f"{LISTS[kind]}summary/"
    assert api.get(summary, query(kind)).json()["total"] == 6
    for where, n in (
        ({"subject": shelf.chemistry.public_id}, 2),
        ({"course": shelf.world.course.public_id}, 4),
        ({"search": "Work 3"}, 1),
    ):
        numbers = api.get(summary, query(kind, **where)).json()
        assert numbers.pop("total") == n
        for show, count in numbers.items():
            rows = api.get(LISTS[kind], query(kind, show=show, **where)).json()
            assert rows["count"] == count, show
        # A card shows its number whichever card is pressed.
        pressed = api.get(summary, query(kind, show=next(iter(numbers)), **where)).json()
        assert pressed == {"total": n, **numbers}


def test_assignment_numbers(api, shelf, student, tenant):
    past = timezone.now() - timedelta(days=1)
    with tenant(shelf.academy):
        late = shelf.add(shelf.physics, due_at=past)["assignments"]
        shelf.add(shelf.physics, is_published=False)
        shelf.add(shelf.physics, due_at=timezone.now() + timedelta(days=1))
        same = {"academy": shelf.academy, "enrollment": student.enrollment}
        Submission.objects.create(assignment=late, status="submitted", **same)
    assert api.get("/api/v1/assignments/summary/").json() == {
        "total": 9, "open": 7, "past_due": 1, "to_mark": 1, "hidden": 1,
    }  # fmt: skip


def test_exam_numbers_and_an_exam_over_two_subjects(api, shelf, student, tenant):
    with tenant(shelf.academy):
        both = shelf.add(shelf.chemistry)["exams"]
        both.lessons.add(shelf.world.lessons[1])
        Exam.objects.filter(pk=both.pk).update(is_published=False, title="Both")
        same = {"academy": shelf.academy, "enrollment": student.enrollment}
        Attempt.objects.create(exam=both, status="submitted", **same)
        Attempt.objects.create(exam=both, status="requested", **same)
    assert api.get("/api/v1/exams/summary/").json() == {
        "total": 7, "published": 6, "draft": 1, "to_mark": 1, "requests": 1,
    }  # fmt: skip
    for subject in (shelf.physics, shelf.chemistry):
        rows = api.get("/api/v1/exams/", query("exams", subject=subject.public_id)).json()
        assert rows["count"] == 3
        # It stands under the first subject of the course, once.
        found = [r["subject_title"] for r in rows["results"] if r["title"] == "Both"]
        assert found == ["Physics"]


def test_books_of_the_whole_course_come_first(api, shelf, tenant):
    with tenant(shelf.academy):
        Material.objects.create(
            academy=shelf.academy, course=shelf.world.course, kind="reference", title="Whole",
            file_name="b.pdf", ready=True, status="draft",
        )  # fmt: skip
    where = query("books", course=shelf.world.course.public_id)
    first = api.get(LISTS["books"], where).json()["results"][0]
    assert (first["title"], first["subject"], first["subject_id"]) == ("Whole", "", None)
    assert api.get(f"{LISTS['books']}summary/", where).json() == {
        "total": 5, "draft": 1, "published": 4, "archived": 0,
    }  # fmt: skip


@pytest.mark.parametrize("kind", LISTS)
def test_a_trainer_sees_only_their_courses(trainer, api_for, make_academy, student, shelf, kind):
    assert trainer.get(LISTS[kind], query(kind)).json()["count"] == 4
    assert trainer.get(f"{LISTS[kind]}summary/", query(kind)).json()["total"] == 4
    assert student.get(f"{LISTS[kind]}summary/").status_code == 403
    stranger = api_for(make_academy(2))
    assert stranger.get(LISTS[kind], query(kind)).json()["count"] == 0
    assert stranger.get(f"{LISTS[kind]}summary/", query(kind)).json()["total"] == 0


def test_subjects_to_choose_from(api, trainer, api_for, make_academy, shelf):
    url = "/api/v1/subjects/"
    r = api.get(url, {"page_size": 2}).json()
    assert r["count"] == 3
    assert [(s["course"], s["title"]) for s in r["results"]] == [
        ("Piano", "Scales"), ("Violin", "Physics"),
    ]  # fmt: skip
    assert api.get(url, {"search": "chem"}).json()["count"] == 1
    assert api.get(url, {"id": shelf.physics.public_id}).json()["results"][0]["title"] == "Physics"
    assert api.get(url, {"course": shelf.world.course.public_id}).json()["count"] == 2
    assert trainer.get(url).json()["count"] == 2
    assert api_for(make_academy(2)).get(url).json()["count"] == 0


def test_queries_do_not_grow(api, shelf, tenant):
    urls = [(url, query(kind, page_size=100)) for kind, url in LISTS.items()]
    urls += [(f"{url}summary/", params) for url, params in urls]
    urls.append(("/api/v1/subjects/", {"page_size": 100}))

    def measure():
        counts = []
        for url, params in urls:
            with CaptureQueriesContext(connection) as ctx:
                assert api.get(url, params).status_code == 200
            counts.append(len(ctx))
        return counts

    measure()
    few = measure()
    with tenant(shelf.academy):
        for n in range(8):
            shelf.add(shelf.chemistry)
            courses.add_item(Subject, shelf.world.course, title=f"More {n}")
    assert measure() == few
