"""The classes a student finds among the materials of a topic and in a subject."""

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from courses.models import Material
from live.models import LiveClass


@pytest.fixture
def add(academy, world, tenant):
    def make(title, status, topic=None, lesson=None, recorded="", ready=True, hours=1):
        with tenant(academy):
            video = None
            if recorded:
                video = Material.objects.create(
                    academy=academy, course=world.course, topic=topic, title=title,
                    kind="recording", ready=ready, status=recorded,
                )  # fmt: skip
            return LiveClass.objects.create(
                academy=academy,
                course=world.course,
                lesson=topic.lesson if topic else lesson,
                topic=topic,
                title=title,
                status=status,
                room_name=title,
                recording=video,
                scheduled_at=timezone.now() - timedelta(hours=hours),
            )

    return make


def titles(student, world, query):
    r = student.get(f"/api/v1/learn/courses/{world.course.public_id}/live-classes/?{query}")
    assert r.status_code == 200, r.json()
    return [row["title"] for row in r.json()["results"]]


def test_topic_shows_its_own_and_whole_lesson_classes(student, world, add):
    topic, other = world.topics[0], world.topics[1]
    add("recorded", "ended", lesson=topic.lesson, recorded="published")
    add("coming", "scheduled", topic=topic)
    add("never started", "scheduled", topic=topic, hours=4)
    add("running", "live", lesson=topic.lesson, hours=4)
    add("nothing saved", "ended", lesson=topic.lesson)
    add("hidden video", "ended", lesson=topic.lesson, recorded="draft")
    add("half sent", "ended", lesson=topic.lesson, recorded="published", ready=False)
    add("cancelled", "cancelled", topic=topic)
    add("elsewhere", "live", topic=other)
    query = f"show=open&for_topic={topic.public_id}"
    assert titles(student, world, query) == ["running", "coming", "recorded"]
    # In the history, a video that is unfinished or hidden is not given.
    query = f"show=history&for_topic={topic.public_id}"
    assert len(titles(student, world, query)) == 5
    r = student.get(f"/api/v1/learn/courses/{world.course.public_id}/live-classes/?{query}")
    videos = [row["title"] for row in r.json()["results"] if row["recording"]]
    assert videos == ["recorded"]


def test_subject_filter_and_locked_lessons(student, world, add):
    add("open", "live", lesson=world.lessons[0])
    locked = add("locked", "ended", lesson=world.lessons[1], recorded="published")
    subject = world.lessons[0].subject.public_id
    url = f"/api/v1/learn/courses/{world.course.public_id}/live-classes/"
    rows = student.get(f"{url}?show=open&subject={subject}").json()["results"]
    assert [r["title"] for r in rows] == ["open", "locked"]
    assert rows[0]["can_join"]
    assert rows[1]["is_locked"] and rows[1]["recording"] is None
    assert titles(student, world, f"show=open&subject={locked.public_id}") == []
    assert student.get(f"{url}?for_topic=x").status_code == 400
    assert student.get(f"{url}?subject=x").status_code == 400


def test_queries_do_not_grow(student, world, add):
    def count():
        with CaptureQueriesContext(connection) as seen:
            titles(student, world, f"show=open&for_topic={world.topics[0].public_id}")
        return len(seen)

    for i in range(2):
        add(f"a{i}", "ended", lesson=world.lessons[0], recorded="published")
    count()
    few = count()
    for i in range(8):
        add(f"b{i}", "ended", lesson=world.lessons[0], recorded="published")
    assert count() == few


def test_upcoming_and_history(student, world, add):
    lesson = world.lessons[0]
    add("later", "scheduled", lesson=lesson, hours=-5)
    add("soon", "scheduled", lesson=lesson, hours=-1)
    add("never started", "scheduled", lesson=lesson, hours=9)
    add("running", "live", lesson=lesson)
    add("old", "ended", lesson=lesson, hours=9)
    add("recorded", "ended", lesson=lesson, recorded="published")
    add("cancelled", "cancelled", lesson=lesson, hours=5)
    assert titles(student, world, "show=upcoming") == ["running", "soon", "later", "never started"]
    assert titles(student, world, "show=history") == ["recorded", "cancelled", "old"]
    everywhere = student.get("/api/v1/learn/live-classes/?show=history").json()["results"]
    assert [r["title"] for r in everywhere] == ["recorded", "cancelled", "old"]
