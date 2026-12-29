from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from courses import services as courses
from courses.models import Lesson, Subject
from progress.models import LessonUnlock, MaterialProgress
from progress.services import merge


def course_url(world):
    return f"/api/v1/learn/courses/{world.course.public_id}/"


def topic_url(world, n):
    return f"{course_url(world)}topics/{world.topics[n].public_id}/"


def states(student, world):
    tree = student.get(course_url(world)).json()["subjects"]
    return [lesson["state"] for lesson in tree[0]["lessons"]]


def opened(student, material):
    return student.post(f"/api/v1/learn/materials/{material.public_id}/opened/")


def report(student, video, ranges, position=0, after=60):
    """Report what was watched, as if `after` seconds had gone by since the last report."""
    MaterialProgress.objects.all_tenants().update(
        last_seen_at=timezone.now() - timedelta(seconds=after)
    )
    return student.post(
        f"/api/v1/learn/materials/{video.public_id}/watched/",
        {"ranges": ranges, "position": position, "duration": 100},
        format="json",
    )


def finish(student, video):
    opened(student, video)
    assert report(student, video, [[0, 95]], 95).json()["completed"]


def test_merge():
    assert merge([[10, 20], [0, 5], [15, 30]]) == [[0, 5], [10, 30]]
    assert merge([[0, 5], [5.5, 9], [2, 3]]) == [[0, 9]]
    assert merge([]) == []


def test_lessons_open_one_after_another(student, world):
    assert states(student, world) == ["open", "locked"]
    assert student.get(topic_url(world, 0)).status_code == 200
    r = student.get(topic_url(world, 1))
    assert r.status_code == 403 and r.json()["error"]["code"] == "lesson_locked"
    assert "Lesson 1" in r.json()["error"]["message"]
    assert opened(student, world.videos[1]).status_code == 403
    assert report(student, world.videos[1], [[0, 9]]).status_code == 403
    finish(student, world.videos[0])
    assert states(student, world) == ["completed", "open"]
    assert student.get(topic_url(world, 1)).status_code == 200
    data = student.get(course_url(world)).json()
    assert (data["done"], data["total"], data["percent"]) == (1, 2, 50)
    assert data["next"]["topic"] == "Lesson 2 topic"
    assert student.get("/api/v1/learn/courses/").json()["results"][0]["percent"] == 50


def test_subjects_are_open_together_and_locks_can_be_off(student, world, tenant):
    with tenant(world.academy):
        other = courses.add_item(Subject, world.course, title="Chemistry")
        courses.add_item(Lesson, other, title="C1")
        courses.add_item(Lesson, other, title="C2")
        Subject.objects.filter(pk=world.subject.pk).update(is_sequential=False)
    tree = student.get(course_url(world)).json()["subjects"]
    assert [x["state"] for s in tree for x in s["lessons"]] == ["open"] * 4


def test_skipping_to_the_end_does_not_finish_a_video(student, world):
    video = world.videos[0]
    opened(student, video)
    r = report(student, video, [[95, 100]], 100)
    assert r.json() == {"percent": 5, "completed": False}
    for _ in range(3):  # watching one part again and again does not help
        r = report(student, video, [[95, 100]], 100)
    assert r.json()["percent"] == 5
    assert report(student, video, [[0, 84]], 84).json()["percent"] == 89
    assert report(student, video, [[84, 87]], 40).json()["completed"]
    seen = student.get(topic_url(world, 0)).json()["materials"][0]["progress"]
    assert seen["position"] == 40 and seen["completed"]


def test_impossible_reports_do_not_count(student, world, tenant):
    video = world.videos[0]
    opened(student, video)
    r = report(student, video, [[0, 100]], 100, after=10)
    assert r.json() == {"percent": 0, "completed": False}
    with tenant(world.academy):
        assert MaterialProgress.objects.get().flagged
    assert report(student, video, [[0, 20]], 20, after=10).json()["percent"] == 20
    # The trainer's own length is used, not the one the student sends.
    body = {"ranges": [[0, 2]], "position": 2, "duration": 2}
    url = f"/api/v1/learn/materials/{video.public_id}/watched/"
    assert not student.post(url, body, format="json").json()["completed"]
    assert student.post(url, {"ranges": [[1]]}, format="json").status_code == 400


def test_required_files_are_finished_by_opening(student, world, tenant):
    with tenant(world.academy):
        link = world.add(world.topics[0], "link", True)
        world.add(world.topics[0], "link", False)
    finish(student, world.videos[0])
    assert states(student, world) == ["in_progress", "locked"]
    assert opened(student, link).json()["completed"]
    assert states(student, world) == ["completed", "open"]


def test_pdf_reading_time_bookmark_and_completion_are_saved(student, world, tenant):
    with tenant(world.academy):
        pdf = world.add(world.topics[0], "reference", True)
        pdf.file_name = "reading.pdf"
        pdf.save(update_fields=["file_name"])
    url = f"/api/v1/learn/materials/{pdf.public_id}/read/"

    assert student.post(url, {"seconds": 20}, format="json").json() == {
        "reading_seconds": 20,
        "bookmarked": False,
        "completed": False,
        "position": 0,
        "percent": 0,
    }
    saved = student.post(url, {"bookmarked": True}, format="json")
    assert saved.json()["bookmarked"] and saved.json()["reading_seconds"] == 20
    done = student.post(url, {"seconds": 40, "complete": True}, format="json")
    done = done.json()
    assert done["reading_seconds"] == 60 and done["bookmarked"] and done["completed"]
    material = next(
        m
        for m in student.get(topic_url(world, 0)).json()["materials"]
        if m["id"] == str(pdf.public_id)
    )
    progress = material["progress"]
    assert progress["reading_seconds"] == 60 and progress["bookmarked"] and progress["completed"]
    assert student.post(url, {"seconds": 61}, format="json").status_code == 400


def test_adding_and_hiding_lessons_later(student, world, tenant):
    finish(student, world.videos[0])
    finish(student, world.videos[1])
    assert student.get(course_url(world)).json()["percent"] == 100
    with tenant(world.academy):
        world.add_lesson("Lesson 3")
    assert states(student, world) == ["completed", "completed", "open"]
    assert student.get(course_url(world)).json()["percent"] == 66
    with tenant(world.academy):
        Lesson.objects.filter(title="Lesson 3").update(is_published=False)
    assert student.get(course_url(world)).json()["percent"] == 100
    assert student.get(topic_url(world, 2)).status_code == 403
    assert opened(student, world.videos[2]).status_code == 403


def test_trainer_sees_progress_and_unlocks(student, make_student, trainer, world):
    second = make_student()
    finish(student, world.videos[0])
    url = f"/api/v1/courses/{world.course.public_id}/progress/"
    rows = trainer.get(f"{url}?ordering=-progress").json()["results"]
    assert [r["percent"] for r in rows] == [50, 0]
    quiet = trainer.get(f"{url}?activity=quiet").json()["results"]
    assert [r["id"] for r in quiet] == [str(second.enrollment.public_id)]
    mine = f"/api/v1/enrollments/{student.enrollment.public_id}/"
    assert trainer.get(f"{mine}progress/").json()["subjects"][0]["percent"] == 50
    assert trainer.get(f"{mine}history/").json()["results"][0]["percent"] == 95

    unlock = f"/api/v1/lessons/{world.lessons[1].public_id}/unlock/"
    body = {"enrollment": str(second.enrollment.public_id)}
    assert trainer.post(unlock, body, format="json").status_code == 400  # say why
    body["reason"] = "Joined late"
    assert trainer.post(unlock, body, format="json").status_code == 204
    assert states(second, world) == ["open", "open"]
    from common.models import AuditLog

    assert AuditLog.objects.get(action="lesson.unlocked").reason == "Joined late"


def test_who_may_see_progress(student, trainer, api_for, academy, make_course, world):
    other = make_course(academy, "Other")
    assert trainer.get(f"/api/v1/courses/{other.public_id}/progress/").status_code == 404
    mine = f"/api/v1/enrollments/{student.enrollment.public_id}/progress/"
    assert student.get(mine).status_code == 403
    assert api_for(academy, "staff").get(mine).status_code == 200
    unlock = f"/api/v1/lessons/{world.lessons[1].public_id}/unlock/"
    body = {"enrollment": str(student.enrollment.public_id), "reason": "x"}
    assert student.post(unlock, body, format="json").status_code == 403
    assert api_for(academy, "staff").post(unlock, body, format="json").status_code == 403


def test_other_academies_see_nothing(student, world, make_academy, api_for, tenant, trainer):
    finish(student, world.videos[0])
    body = {"enrollment": str(student.enrollment.public_id), "reason": "x"}
    unlock = f"/api/v1/lessons/{world.lessons[1].public_id}/unlock/"
    trainer.post(unlock, body, format="json")
    two = make_academy(2)
    other = api_for(two)
    mine = f"/api/v1/enrollments/{student.enrollment.public_id}/"
    for url in (f"{mine}progress/", f"{mine}history/"):
        assert other.get(url).status_code == 404
    assert other.get(f"/api/v1/courses/{world.course.public_id}/progress/").status_code == 404
    assert other.post(unlock, body, format="json").status_code in (400, 404)
    assert opened(api_for(two, "student"), world.videos[0]).status_code == 404
    with tenant(two):
        assert not MaterialProgress.objects.exists() and not LessonUnlock.objects.exists()


def test_started_lessons_cannot_be_deleted(student, trainer, world):
    finish(student, world.videos[0])
    for url in (f"subjects/{world.subject.public_id}", f"lessons/{world.lessons[0].public_id}"):
        assert trainer.delete(f"/api/v1/{url}/").status_code == 409
    assert trainer.delete(f"/api/v1/topics/{world.topics[1].public_id}/").status_code == 204


def test_notes_belong_to_a_video_of_the_same_topic(api, world, tenant):
    with tenant(world.academy):
        notes = world.add(world.topics[0], "link", False)
    url = f"/api/v1/materials/{notes.public_id}/"
    right, wrong = ({"related_video": str(v.public_id)} for v in world.videos)
    assert api.patch(url, wrong, format="json").status_code == 409
    r = api.patch(url, {**right, "description": "Read me"}, format="json")
    assert r.json()["related_video"] == right["related_video"]
    assert r.json()["description"] == "Read me"


def test_queries_do_not_grow(student, make_student, trainer, world, tenant):
    finish(student, world.videos[0])
    urls = [
        (student, course_url(world)),
        (student, f"{course_url(world)}history/"),
        (student, "/api/v1/learn/courses/"),
        (trainer, f"/api/v1/courses/{world.course.public_id}/progress/"),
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
    with tenant(world.academy):
        for n in range(3, 9):
            world.add_lesson(f"Lesson {n}")
    for _ in range(4):
        finish(make_student(), world.videos[0])
    finish(student, world.videos[1])
    assert measure() == few


def test_place_is_kept_after_skipping_and_after_finishing(student, world):
    def place():
        return student.get(topic_url(world, 0)).json()["materials"][0]["progress"]["position"]

    video = world.videos[0]
    opened(student, video)
    assert report(student, video, [], 42).status_code == 200  # skipped there, watched nothing
    assert place() == 42
    finish(student, video)
    report(student, video, [[10, 15]], 15)  # watching it again
    opened(student, video)
    assert place() == 15


def test_course_files_include_unlocked_lesson_materials(student, world, tenant):
    from courses.models import Material

    with tenant(world.academy):
        course_wide = Material.objects.create(
            academy=world.academy,
            course=world.course,
            topic=None,
            kind="link",
            title="Course Guide",
            url="https://example.com",
            ready=True,
        )
        lesson1_ref = world.add(world.topics[0], "link", False)
        lesson2_ref = world.add(world.topics[1], "link", False)

    # Lesson 1 is open and Lesson 2 is locked: only whole-course + Lesson 1 files show (no videos).
    mats = student.get(course_url(world)).json()["materials"]
    ids = {m["id"] for m in mats}
    assert str(course_wide.public_id) in ids
    assert str(lesson1_ref.public_id) in ids
    assert str(lesson2_ref.public_id) not in ids
    assert str(world.videos[0].public_id) not in ids

    # Completing Lesson 1 unlocks Lesson 2 files too (still excluding videos).
    finish(student, world.videos[0])
    mats = student.get(course_url(world)).json()["materials"]
    ids = {m["id"] for m in mats}
    assert str(lesson2_ref.public_id) in ids
    assert str(world.videos[1].public_id) not in ids
