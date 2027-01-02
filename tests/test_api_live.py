from datetime import timedelta
from uuid import uuid4

import pytest
from django.core import mail
from django.utils import timezone

from common.context import tenant_context
from courses import services as course_services
from courses.models import Material
from enrollments.models import StudentPlan
from enrollments.services import enroll
from live import native
from live.models import LiveClass
from liveclass.attendance import Stay
from notifications.models import Notification
from progress.models import MaterialProgress
from progress.services import unlock_lesson
from tenants.models import UsageCounter

WEBM = b"\x1a\x45\xdf\xa3" + b"w" * 200


@pytest.fixture(autouse=True)
def media_files(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    return tmp_path


def _complete_lesson_1(student_client, world):
    video = world.videos[0]
    student_client.post(f"/api/v1/learn/materials/{video.public_id}/opened/")
    MaterialProgress.objects.all_tenants().update(
        last_seen_at=timezone.now() - timedelta(seconds=60)
    )
    r = student_client.post(
        f"/api/v1/learn/materials/{video.public_id}/watched/",
        {"ranges": [[0, 95]], "position": 95, "duration": 100},
        format="json",
    )
    assert r.status_code == 200 and r.json()["completed"]


def test_trainer_schedules_live_class_notifies_only_unlocked_members(
    trainer, world, make_student, api_for, academy, make_course, django_capture_on_commit_callbacks
):
    unlocked_student = make_student()
    locked_student = make_student()
    _complete_lesson_1(unlocked_student, world)

    # Student in a different course must not be notified or able to access.
    other_course = make_course(academy, "Piano")
    outsider = api_for(academy, "student")
    with tenant_context(academy.pk):
        enroll(
            academy,
            actor=outsider.member.user,
            student=outsider.member,
            course=other_course,
            plan=other_course.plans.get(),
        )

    mail.outbox.clear()
    Notification.objects.all_tenants().delete()  # those about being enrolled
    when = (timezone.now() + timedelta(hours=2)).isoformat()
    with django_capture_on_commit_callbacks(execute=True):
        res = trainer.post(
            "/api/v1/live-classes/",
            {
                "topic": str(world.topics[1].public_id),
                "title": "Lesson 2 Live Doubt Clearing",
                "scheduled_at": when,
                "duration_minutes": 45,
            },
            format="json",
        )
    assert res.status_code == 201, res.json()
    body = res.json()
    assert body["course"] == str(world.course.public_id)
    assert body["lesson"] == str(world.lessons[1].public_id)
    assert body["topic"] == str(world.topics[1].public_id)
    assert "jitsi" not in str(body)

    # Only the student for whom Lesson 2 is unlocked got notified in-app and by email.
    assert [m.to[0] for m in mail.outbox] == [unlocked_student.member.user.email]
    assert "Lesson 2 Live Doubt Clearing" in mail.outbox[0].subject
    assert "Scheduled time:" in mail.outbox[0].body

    unlocked_notifs = unlocked_student.get("/api/v1/notifications/").json()
    assert unlocked_notifs["unread_count"] == 1
    assert unlocked_notifs["results"][0]["live_class_id"] == body["id"]
    assert locked_student.get("/api/v1/notifications/").json()["count"] == 0
    assert outsider.get("/api/v1/notifications/").json()["count"] == 0

    # Read / read-all endpoints work for the notified student.
    nid = unlocked_notifs["results"][0]["id"]
    assert unlocked_student.post(f"/api/v1/notifications/{nid}/read/").status_code == 200
    assert unlocked_student.get("/api/v1/notifications/").json()["unread_count"] == 0


def test_lesson_locking_and_ongoing_completed_attendance_rules(
    trainer, world, make_student, api_for, academy, tenant, django_capture_on_commit_callbacks
):
    ongoing_student = make_student()
    completed_student = make_student()
    _complete_lesson_1(completed_student, world)

    # Lesson 1 is ongoing for ongoing_student and completed for completed_student.
    with django_capture_on_commit_callbacks(execute=True):
        lc1 = trainer.post(
            "/api/v1/live-classes/",
            {
                "topic": str(world.topics[0].public_id),
                "title": "Lesson 1 Live",
                "scheduled_at": timezone.now().isoformat(),
                "duration_minutes": 30,
            },
            format="json",
        ).json()
        lc2 = trainer.post(
            "/api/v1/live-classes/",
            {
                "topic": str(world.topics[1].public_id),
                "title": "Lesson 2 Live",
                "scheduled_at": timezone.now().isoformat(),
                "duration_minutes": 30,
            },
            format="json",
        ).json()

    assert trainer.post(f"/api/v1/live-classes/{lc1['id']}/start/").status_code == 200
    assert trainer.post(f"/api/v1/live-classes/{lc2['id']}/start/").status_code == 200

    # Both ongoing & completed Lesson 1 students can attend Lesson 1 live class.
    assert ongoing_student.post(f"/api/v1/learn/live-classes/{lc1['id']}/join/").status_code == 200
    res_c = completed_student.post(f"/api/v1/learn/live-classes/{lc1['id']}/join/")
    assert res_c.status_code == 200

    # Lesson 2 is locked for ongoing_student -> hidden room info and 403 on join!
    list_res = ongoing_student.get(
        f"/api/v1/learn/courses/{world.course.public_id}/live-classes/"
    ).json()
    by_id = {row["id"]: row for row in list_res["results"]}
    assert by_id[lc1["id"]]["can_attend"] is True
    assert by_id[lc2["id"]]["can_attend"] is False
    assert by_id[lc2["id"]]["is_locked"] is True
    assert by_id[lc2["id"]]["room_name"] == ""
    assert ongoing_student.post(f"/api/v1/learn/live-classes/{lc2['id']}/join/").status_code == 403

    # Completed student has Lesson 2 unlocked -> can join Lesson 2!
    join2 = completed_student.post(f"/api/v1/learn/live-classes/{lc2['id']}/join/")
    assert join2.status_code == 200
    assert join2.json()["ticket"]

    # If trainer overrides/unlocks Lesson 2 for ongoing_student, they can now join too!
    with tenant(academy):
        unlock_lesson(
            world.lessons[1],
            ongoing_student.enrollment,
            reason="Allowed for live session",
            actor=trainer.member.user,
        )
    assert ongoing_student.post(f"/api/v1/learn/live-classes/{lc2['id']}/join/").status_code == 200


def test_subject_scoped_student_cannot_join_unpaid_subject_live_class(
    trainer, world, api_for, academy, tenant, django_capture_on_commit_callbacks
):
    with tenant(academy):
        sub2 = course_services.add_item(
            world.subject.__class__, world.course, title="Chemistry", is_sequential=False
        )
        les2 = course_services.add_item(world.lessons[0].__class__, sub2, title="Atoms")
        top2 = course_services.add_item(world.topics[0].__class__, les2, title="Protons")
        p1 = StudentPlan.objects.create(
            academy=academy, course=world.course, subject=world.subject, name="Physics", type="free"
        )
        StudentPlan.objects.create(
            academy=academy,
            course=world.course,
            subject=sub2,
            name="Chem",
            type="one_time",
            price=500,
        )
        student_member = None
    # Create student enrolled only in Physics (world.subject), not Chemistry (sub2)
    s_client = api_for(academy, "student")
    student_member = s_client.member
    with tenant(academy):
        enroll(
            academy,
            actor=student_member.user,
            student=student_member,
            course=world.course,
            plan=p1,
            subjects=[world.subject],
        )
    with django_capture_on_commit_callbacks(execute=True):
        lc = trainer.post(
            "/api/v1/live-classes/",
            {
                "topic": str(top2.public_id),
                "title": "Chem Live",
                "scheduled_at": timezone.now().isoformat(),
            },
            format="json",
        ).json()
    trainer.post(f"/api/v1/live-classes/{lc['id']}/start/")
    assert s_client.post(f"/api/v1/learn/live-classes/{lc['id']}/join/").status_code == 403


def test_recording_attendance_and_usage_saved_on_live_class_end(
    trainer,
    world,
    make_student,
    academy,
    tenant,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    s1 = make_student()
    s2 = make_student()  # eligible (Lesson 1) but will not join -> absent

    with django_capture_on_commit_callbacks(execute=True):
        lc = trainer.post(
            "/api/v1/live-classes/",
            {
                "topic": str(world.topics[0].public_id),
                "title": "Recorded Session",
                "scheduled_at": timezone.now().isoformat(),
                "duration_minutes": 1,
            },
            format="json",
        ).json()

    start = trainer.post(f"/api/v1/live-classes/{lc['id']}/start/")
    assert start.status_code == 200

    # The realtime service reports that student 1 is in the room
    assert s1.post(f"/api/v1/learn/live-classes/{lc['id']}/join/").status_code == 200
    now = timezone.now()
    stay = {"id": str(uuid4()), "joined_at": now, "seen_at": now + timedelta(seconds=60)}
    here = [
        {
            "id": str(s1.member.public_id),
            "role": "student",
            "stay": Stay(**stay, member=str(s1.member.public_id), seconds=60),
        }
    ]
    answer = native.recheck(lc["id"], here)
    assert (answer["open"], answer["remove"]) == (True, [])

    # Student 1 was there for the whole class of one minute
    LiveClass.objects.all_tenants().update(started_at=now)
    monkeypatch.setattr(timezone, "now", lambda: now + timedelta(seconds=60))

    # Trainer uploads/saves recording for the live class
    rec_init = trainer.post(
        f"/api/v1/live-classes/{lc['id']}/recording/",
        {"file_name": "session.webm", "size": len(WEBM), "duration_seconds": 60},
        format="json",
    )
    assert rec_init.status_code == 201, rec_init.json()
    mat_id = rec_init.json()["id"]
    chunk = trainer.put(
        f"/api/v1/materials/{mat_id}/chunk/?offset=0",
        WEBM,
        content_type="application/octet-stream",
    )
    assert chunk.status_code == 200 and chunk.json()["ready"] is True

    # End live class -> attendance finalized & usage counted
    end = trainer.post(f"/api/v1/live-classes/{lc['id']}/end/")
    assert end.status_code == 200
    assert end.json()["status"] == "ended"
    assert end.json()["recording"]["id"] == mat_id

    # Saved as optional recording on the topic so students can watch it in TopicPage too
    with tenant(academy):
        mat = Material.objects.get(public_id=mat_id)
        assert mat.topic_id == world.topics[0].pk
        assert mat.is_required is False
        assert (
            UsageCounter.objects.get(
                academy=academy, period=timezone.now().strftime("%Y-%m")
            ).live_minutes
            >= 1
        )

    # Attendance report shows s1 present and s2 absent
    report = trainer.get(f"/api/v1/live-classes/{lc['id']}/attendance/").json()["results"]
    by_student = {r["student_email"]: r for r in report}
    assert by_student[s1.member.user.email]["status"] == "present"
    assert by_student[s2.member.user.email]["status"] == "absent"

    # Eligible student can fetch the recording from live class detail
    detail = s1.get(f"/api/v1/learn/live-classes/{lc['id']}/").json()
    assert detail["recording"]["id"] == mat_id


def test_reschedule_cancel_and_permissions(
    trainer, world, make_student, api_for, academy, make_academy, django_capture_on_commit_callbacks
):
    s1 = make_student()
    when1 = timezone.now() + timedelta(days=1)
    when2 = timezone.now() + timedelta(days=2)

    with django_capture_on_commit_callbacks(execute=True):
        lc = trainer.post(
            "/api/v1/live-classes/",
            {
                "lesson": str(world.lessons[0].public_id),
                "title": "Lesson 1 Workshop",
                "scheduled_at": when1.isoformat(),
            },
            format="json",
        ).json()

    # Student cannot create or start or cancel
    assert s1.post("/api/v1/live-classes/", {}, format="json").status_code == 403
    assert s1.post(f"/api/v1/live-classes/{lc['id']}/start/").status_code == 403

    # Unassigned trainer cannot access this course's live classes
    other_trainer = api_for(academy, "trainer")
    assert other_trainer.get(f"/api/v1/live-classes/{lc['id']}/").status_code == 404

    # Another academy cannot see it either
    other_academy = make_academy(2)
    other_admin = api_for(other_academy)
    assert other_admin.get(f"/api/v1/live-classes/{lc['id']}/").status_code == 404

    mail.outbox.clear()
    with django_capture_on_commit_callbacks(execute=True):
        upd = trainer.patch(
            f"/api/v1/live-classes/{lc['id']}/",
            {"scheduled_at": when2.isoformat()},
            format="json",
        )
    assert upd.status_code == 200
    assert "rescheduled" in mail.outbox[0].subject.lower()

    mail.outbox.clear()
    with django_capture_on_commit_callbacks(execute=True):
        cancel = trainer.post(f"/api/v1/live-classes/{lc['id']}/cancel/")
    assert cancel.status_code == 200 and cancel.json()["status"] == "cancelled"
    assert "cancelled" in mail.outbox[0].subject.lower()


def test_student_dashboard_live_list_and_non_sequential_subject(
    trainer, world, make_student, academy, make_academy, tenant, django_capture_on_commit_callbacks
):
    with tenant(academy):
        world.subject.is_sequential = False
        world.subject.save(update_fields=["is_sequential"])

    s1 = make_student()
    with django_capture_on_commit_callbacks(execute=True):
        lc2 = trainer.post(
            "/api/v1/live-classes/",
            {
                "topic": str(world.topics[1].public_id),
                "title": "Open Subject Lesson 2 Live",
                "scheduled_at": (timezone.now() + timedelta(hours=1)).isoformat(),
            },
            format="json",
        ).json()

    trainer.post(f"/api/v1/live-classes/{lc2['id']}/start/")

    # With is_sequential=False, Lesson 2 is unlocked for s1 and appears in /learn/live-classes/
    feed = s1.get("/api/v1/learn/live-classes/").json()
    assert feed["count"] == 1
    assert feed["results"][0]["can_attend"] is True
    assert feed["results"][0]["can_join"] is True
    assert s1.post(f"/api/v1/learn/live-classes/{lc2['id']}/join/").status_code == 200

    # Tenant isolation for LiveClass & Notification
    other_academy = make_academy(2)
    with tenant_context(other_academy.pk):
        assert not LiveClass.objects.exists()
        assert not Notification.objects.exists()


def test_live_class_lists_show_the_newest_added_first(
    trainer, world, make_student, api_for, academy
):
    student = make_student()
    # The first one added has the latest time, so the two orders are different.
    for title, hours in [("First", 9), ("Second", 1), ("Third", 5)]:
        res = trainer.post(
            "/api/v1/live-classes/",
            {
                "topic": str(world.topics[0].public_id),
                "title": title,
                "scheduled_at": (timezone.now() + timedelta(hours=hours)).isoformat(),
            },
            format="json",
        )
        assert res.status_code == 201, res.json()

    def titles(client, url):
        return [row["title"] for row in client.get(url).json()["results"]]

    course = world.course.public_id
    newest = ["Third", "Second", "First"]
    by_schedule = ["First", "Third", "Second"]
    staff_url = f"/api/v1/live-classes/?course={course}"
    assert titles(trainer, staff_url) == newest
    assert titles(api_for(academy, "academy_admin"), staff_url) == newest
    assert titles(trainer, f"{staff_url}&ordering=-scheduled") == by_schedule
    for url in (f"/api/v1/learn/courses/{course}/live-classes/", "/api/v1/learn/live-classes/"):
        assert titles(student, url) == newest
        assert titles(student, f"{url}?ordering=-scheduled") == by_schedule
