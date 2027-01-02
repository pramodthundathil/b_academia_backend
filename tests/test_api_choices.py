"""The lists behind dropdowns: a few rows at a time, found by typing."""

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from courses import services as courses
from courses.models import Category, Lesson, Material, Subject, Topic
from enrollments.models import Enrollment, StudentPlan, SubjectAccess
from enrollments.selectors import usable


@pytest.fixture
def second(academy, world, tenant):
    """Another subject of the course, with one lesson of two topics."""
    with tenant(academy):
        subject = courses.add_item(Subject, world.course, title="Chemistry")
        lesson = courses.add_item(Lesson, subject, title="Atoms")
        for title in ("Electrons", "Nucleus"):
            courses.add_item(Topic, lesson, title=title)
        return subject, lesson


def titles(client, url, **params):
    r = client.get(f"/api/v1/{url}/", params)
    assert r.status_code == 200, r.content
    return [row.get("title") or row.get("name") for row in r.json()["results"]]


def test_three_at_a_time(api, academy, tenant):
    with tenant(academy):
        for name in ("Arts", "Maths", "Music", "Sport"):
            Category.objects.create(academy=academy, name=name)
    r = api.get("/api/v1/categories/", {"page_size": 3}).json()
    assert (r["count"], [c["name"] for c in r["results"]]) == (4, ["Arts", "Maths", "Music"])
    assert titles(api, "categories", page_size=3, page=2) == ["Sport"]
    assert titles(api, "categories", search="m") == ["Maths", "Music"]
    assert titles(api, "categories", search="mu") == ["Music"]
    assert titles(api, "categories", id=r["results"][0]["id"]) == ["Arts"]


def test_lessons_and_topics_to_choose_from(api, world, second):
    subject, lesson = second
    course = world.course.public_id
    assert titles(api, "lessons", course=course)[-1] == "Atoms"
    assert len(titles(api, "lessons", course=course)) == 3
    assert titles(api, "lessons", subject=subject.public_id) == ["Atoms"]
    assert titles(api, "lessons", course=course, search="chem") == ["Atoms"]
    assert titles(api, "topics", lesson=lesson.public_id) == ["Electrons", "Nucleus"]
    assert titles(api, "topics", lesson=lesson.public_id, search="nuc") == ["Nucleus"]
    assert titles(api, "topics", course=course, search="atoms") == ["Electrons", "Nucleus"]


def test_typing_does_not_match_a_parent_that_is_not_shown(api, world, second):
    """Every subject of Violin would match "v" by the name of its course."""
    assert titles(api, "subjects", course=world.course.public_id, search="v") == []
    assert len(titles(api, "subjects", search="violin")) == 2
    assert titles(api, "lessons", subject=second[0].public_id, search="chem") == []


@pytest.mark.parametrize("url", ["lessons", "topics"])
def test_only_their_own(
    trainer, student, api_for, make_academy, make_course, academy, tenant, second, url
):
    other = make_course(academy, "Piano")
    with tenant(academy):
        lesson = courses.add_item(Lesson, courses.add_item(Subject, other, title="S"), title="Hid")
        courses.add_item(Topic, lesson, title="Hid")
    assert "Hid" not in titles(trainer, url) and titles(trainer, url)
    assert student.get(f"/api/v1/{url}/").status_code == 403
    assert titles(api_for(make_academy(2)), url) == []


def test_plans_that_cover_a_subject(api, academy, world, second, tenant):
    with tenant(academy):
        for name, subject in (("Physics fee", world.subject), ("Chemistry fee", second[0])):
            StudentPlan.objects.create(
                academy=academy, course=world.course, subject=subject, name=name, type="free"
            )
    where = {"course": world.course.public_id, "covers": second[0].public_id}
    assert sorted(titles(api, "student-plans", **where)) == ["Chemistry fee", "Free"]
    assert titles(api, "student-plans", **where, search="chem") == ["Chemistry fee"]


def test_roles_for_staff(api):
    everyone = api.get("/api/v1/roles/", {"page_size": 100}).json()["results"]
    staff = api.get("/api/v1/roles/", {"page_size": 100, "for": "staff"}).json()["results"]
    assert {"student", "trainer"} <= {r["base_type"] for r in everyone}
    assert staff == [r for r in everyone if r["base_type"] not in ("student", "trainer")]


def test_videos_of_one_topic(api, academy, world, second, tenant):
    with tenant(academy):
        topic = second[1].topics.first()
        Material.objects.create(
            academy=academy, course=world.course, topic=topic, kind="recording", title="Clip",
            ready=True,
        )  # fmt: skip
    assert titles(api, "materials", topic=topic.public_id, kind="recording") == ["Clip"]


def test_usable_courses_follow_the_access_rule(student, academy, world, tenant):
    e, now = student.enrollment, timezone.now()
    late, ok, day = now - timedelta(days=5), now + timedelta(days=5), timedelta(days=1)
    with tenant(academy):
        plan = StudentPlan.objects.get(pk=e.plan_id)
        part = SubjectAccess.objects.create(
            academy=academy, enrollment=e, subject=world.subject, plan=plan
        )

        def check(expected):
            found = usable(Enrollment.objects.all()).filter(pk=e.pk).exists()
            assert found == Enrollment.objects.get(pk=e.pk).has_access == expected

        def change(row, **values):
            type(row).objects.filter(pk=row.pk).update(**values)

        check(True)
        for bad, good in (
            ({"status": "frozen"}, {"status": "active"}),
            ({"access_expires_at": late}, {"access_expires_at": ok}),
            ({"payment_status": "pending"}, {"payment_status": "paid"}),
        ):
            change(e, **bad)
            check(False)
            change(e, **good)
            check(True)
        for row in (e, part):
            if row is part:
                change(e, access_scope="subjects")
                change(part, payment_status="pending")
                check(False)
                change(part, payment_status="paid")
                check(True)
            change(row, subscription_valid_until=late)
            change(plan, grace_days=3)
            check(False)
            change(plan, grace_days=6)
            check(True)
            change(row, subscription_valid_until=now + day)
            check(True)

    url = "learn/courses"
    assert student.get(f"/api/v1/{url}/?usable&search=vio").json()["count"] == 1
    assert student.get(f"/api/v1/{url}/?usable&search=zzz").json()["count"] == 0
    with tenant(academy):
        type(world.course).objects.filter(pk=world.course.pk).update(status="archived")
    assert student.get(f"/api/v1/{url}/?usable").json()["count"] == 0
    assert student.get(f"/api/v1/{url}/").json()["count"] == 1


def test_queries_do_not_grow(api, academy, world, second, tenant):
    urls = [f"/api/v1/{u}/?page_size=100" for u in ("categories", "lessons", "topics")]

    def measure():
        counts = []
        for url in urls:
            with CaptureQueriesContext(connection) as ctx:
                assert api.get(url).status_code == 200
            counts.append(len(ctx))
        return counts

    with tenant(academy):
        Category.objects.create(academy=academy, name="First")
    measure()
    few = measure()
    with tenant(academy):
        for n in range(6):
            Category.objects.create(academy=academy, name=f"C{n}")
            lesson = courses.add_item(Lesson, second[0], title=f"L{n}")
            courses.add_item(Topic, lesson, title=f"T{n}")
    assert measure() == few
