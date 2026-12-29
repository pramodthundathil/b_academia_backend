import io
import os
from datetime import timedelta
from pathlib import Path

import pikepdf
import pytest
from django.utils import timezone

from courses import files, services
from courses.models import CourseTrainer, Lesson, Material, Subject, Topic
from enrollments.services import enroll


def make_pdf(pages=3, noise=0, **save) -> bytes:
    """A PDF with "Page 1" and so on in it. `noise` puts that many random bytes on each page."""
    out = io.BytesIO()
    with pikepdf.new() as pdf:
        for n in range(pages):
            page = pdf.add_blank_page()
            page.Contents = pdf.make_stream(b"%% Page %d" % (n + 1))
            if noise:
                page.obj.Noise = pdf.make_stream(os.urandom(noise))
        pdf.save(out, **save)
    return out.getvalue()


PDF = make_pdf()
SIZE = len(PDF)
MP4 = b"\x00\x00\x00\x18ftypmp42" + b"v" * 988


@pytest.fixture(autouse=True)
def media_files(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    return tmp_path


@pytest.fixture
def make_topic(make_course, tenant):
    def make(academy, title="Violin"):
        course = make_course(academy, title)
        with tenant(academy):
            subject = services.add_item(Subject, course, title="S")
            lesson = services.add_item(Lesson, subject, title="L")
            return course, services.add_item(Topic, lesson, title="T")

    return make


@pytest.fixture
def topic(academy, make_topic):
    return make_topic(academy)


@pytest.fixture
def trainer_api(api_for, academy, make_member, topic, tenant):
    trainer = make_member(academy, "trainer")
    with tenant(academy):
        CourseTrainer.objects.create(academy=academy, course=topic[0], trainer=trainer)
    return api_for(academy, trainer)


@pytest.fixture
def student_api(api_for, academy, make_member, topic, tenant):
    student = make_member(academy, "student")
    course = topic[0]
    with tenant(academy):
        enroll(academy, actor=student.user, student=student, course=course, plan=course.plans.get())
    return api_for(academy, student)


def start(api, topic, name="notes.pdf", size=SIZE, kind="reference", **extra):
    body = {
        "course": str(topic[0].public_id),
        "topic": str(topic[1].public_id),
        "kind": kind,
        "file_name": name,
        "size": size,
        **extra,
    }
    return api.post("/api/v1/materials/", body, format="json")


def put(api, pk, data, offset=0):
    return api.put(
        f"/api/v1/materials/{pk}/chunk/?offset={offset}",
        data,
        content_type="application/octet-stream",
    )


def upload(api, topic, name="notes.pdf", data=PDF, kind="reference"):
    r = start(api, topic, name, len(data), kind)
    assert r.status_code == 201, r.json()
    r2 = put(api, r.json()["id"], data)
    assert r2.status_code == 200 and r2.json()["ready"], r2.json()
    return r.json()


def test_trainer_uploads_a_recording_with_references(trainer_api, topic):
    upload(trainer_api, topic, "class.mp4", MP4, "recording")
    upload(trainer_api, topic)
    upload(trainer_api, topic, "app.py", b"print('hi')")
    link = start(trainer_api, topic, kind="link", url="https://example.com", title="Site")
    assert link.status_code == 201
    data = trainer_api.get(f"/api/v1/topics/{topic[1].public_id}/").json()
    assert [m["view"] for m in data["materials"]] == ["video", "pdf", "text", ""]
    tree = trainer_api.get(f"/api/v1/courses/{topic[0].public_id}/curriculum/").json()
    shown = tree[0]["lessons"][0]["topics"][0]
    assert (shown["recordings"], shown["references"]) == (1, 3)


def test_upload_in_pieces_survives_repeats(trainer_api, topic, client, media_files):
    pk = start(trainer_api, topic).json()["id"]
    assert trainer_api.get("/api/v1/materials/").json()["count"] == 0  # not finished yet
    assert put(trainer_api, pk, PDF[:60]).json() == {"received": 60, "ready": False}
    assert put(trainer_api, pk, PDF[:60]).json()["received"] == 60  # sent twice
    assert put(trainer_api, pk, PDF[60:], 99).json()["received"] == 60  # wrong place
    assert put(trainer_api, pk, PDF[60:], 60).json()["ready"]
    item = trainer_api.get("/api/v1/materials/").json()["results"][0]
    assert b"".join(client.get(item["link"]).streaming_content) == PDF


def test_bad_uploads(trainer_api, topic):
    assert start(trainer_api, topic, "virus.exe").status_code == 409
    assert start(trainer_api, topic, "notes.pdf", kind="recording").status_code == 409
    assert start(trainer_api, topic, size=201 * 1024**2).status_code == 409
    assert start(trainer_api, topic, size=0).status_code == 400
    js = start(trainer_api, topic, kind="link", url="javascript:alert(1)")
    assert js.status_code == 400
    pk = start(trainer_api, topic).json()["id"]
    assert put(trainer_api, pk, b"MZ not a pdf").status_code == 409
    assert put(trainer_api, pk, PDF + b"more").status_code == 409


def test_storage_limit(trainer_api, topic, academy):
    plan = academy.subscription.plan
    plan.storage_gb = 1
    plan.save()
    r = start(trainer_api, topic, "class.mp4", 2 * 1024**3, "recording")
    assert r.json()["error"]["code"] == "limit_reached"


def test_who_may_upload(api_for, academy, topic, make_topic, trainer_api, student_api):
    assert start(student_api, topic).status_code == 403
    assert start(api_for(academy, "staff"), topic).status_code == 403
    not_mine = make_topic(academy, "Piano")
    assert start(trainer_api, not_mine).status_code == 404
    mixed = (topic[0], not_mine[1])
    assert start(trainer_api, mixed).status_code == 409


def test_trainer_deletes_only_their_own(trainer_api, api, topic, media_files):
    theirs, own = upload(api, topic), upload(trainer_api, topic)
    url = "/api/v1/materials/{}/"
    assert put(trainer_api, start(api, topic).json()["id"], PDF).status_code == 403
    assert trainer_api.delete(url.format(theirs["id"])).status_code == 403
    assert trainer_api.delete(url.format(own["id"])).status_code == 204
    r = trainer_api.patch(url.format(theirs["id"]), {"title": "x"}, format="json")
    assert r.status_code == 403
    assert api.patch(url.format(theirs["id"]), {"title": "x"}, format="json").status_code == 200


def test_files_leave_the_disk(api, topic, media_files, django_capture_on_commit_callbacks):
    upload(api, topic)
    on_disk = lambda: [p for p in Path(media_files).rglob("*") if p.is_file()]  # noqa: E731
    assert len(on_disk()) == 1
    with django_capture_on_commit_callbacks(execute=True):
        api.delete(f"/api/v1/topics/{topic[1].public_id}/")
    assert on_disk() == []


def test_student_reads_topics(student_api, api, topic, client):
    upload(api, topic)
    upload(api, topic, "page.html", b"<script>alert(1)</script>")
    mine = student_api.get("/api/v1/learn/courses/").json()
    assert mine["count"] == 1 and mine["results"][0]["has_access"]
    base = f"/api/v1/learn/courses/{topic[0].public_id}/"
    assert student_api.get(base).json()["subjects"][0]["lessons"][0]["topics"]
    pdf, html = student_api.get(f"{base}topics/{topic[1].public_id}/").json()["materials"]
    r = client.get(pdf["link"])
    assert r["Content-Type"] == "application/pdf" and r["X-Frame-Options"] == "SAMEORIGIN"
    r = client.get(html["link"])  # never runs as a page
    assert r["Content-Type"].startswith("text/plain")
    assert r["X-Content-Type-Options"] == "nosniff"
    assert "attachment" in client.get(pdf["link"] + "?download")["Content-Disposition"]


def test_student_without_access(student_api, api_for, academy, topic, tenant):
    base = f"/api/v1/learn/courses/{topic[0].public_id}/"
    urls = [base, f"{base}topics/{topic[1].public_id}/"]
    outsider = api_for(academy, "student")
    assert [outsider.get(u).status_code for u in urls] == [403, 403]
    assert outsider.get("/api/v1/learn/courses/").json()["count"] == 0
    from enrollments.models import Enrollment

    with tenant(academy):
        Enrollment.objects.update(access_expires_at=timezone.now() - timedelta(minutes=1))
    assert [student_api.get(u).status_code for u in urls] == [403, 403]


def test_topic_must_be_in_the_open_course(student_api, academy, topic, make_topic):
    other = make_topic(academy, "Piano")
    url = f"/api/v1/learn/courses/{topic[0].public_id}/topics/{other[1].public_id}/"
    assert student_api.get(url).status_code == 404


def test_video_can_be_skipped_through(api, topic, client):
    upload(api, topic, "class.mp4", MP4, "recording")
    link = api.get("/api/v1/materials/").json()["results"][0]["link"]
    r = client.get(link, headers={"Range": "bytes=10-19"})
    assert (r.status_code, r.content) == (206, MP4[10:20])
    assert r["Content-Range"] == "bytes 10-19/1000"
    assert client.get(link, headers={"Range": "bytes=-5"}).content == MP4[-5:]
    assert client.get(link, headers={"Range": "bytes=990-"}).content == MP4[990:]
    assert client.get(link, headers={"Range": "bytes=5000-"}).status_code == 416


def test_links_stop_working(student_api, api, topic, client, monkeypatch):
    upload(api, topic)
    base = f"/api/v1/learn/courses/{topic[0].public_id}/topics/{topic[1].public_id}/"
    link = student_api.get(base).json()["materials"][0]["link"]
    assert client.get(link).status_code == 200
    assert client.get(link[:-3] + "xx/").status_code == 404
    member = student_api.member
    member.status = "suspended"
    member.save()
    assert client.get(link).status_code == 404
    member.status = "active"
    member.save()
    monkeypatch.setattr(files, "LINK_MAX_AGE", -1)
    assert client.get(link).status_code == 404


def test_other_academies_cannot_reach_files(make_academy, api_for, api, topic, tenant):
    item = upload(api, topic)
    two = make_academy(2)
    other = api_for(two)
    assert other.get("/api/v1/materials/").json()["count"] == 0
    assert other.delete(f"/api/v1/materials/{item['id']}/").status_code == 404
    assert put(other, item["id"], PDF).status_code == 404
    assert start(other, topic).status_code == 400
    assert other.get(f"/api/v1/topics/{topic[1].public_id}/").status_code == 404
    with tenant(two):
        assert not Material.objects.exists()


def test_abandoned_uploads_are_cleared(api, topic, tenant, academy):
    start(api, topic)
    upload(api, topic)
    with tenant(academy):
        Material.objects.update(updated_at=timezone.now() - timedelta(days=2))
        services.clear_unfinished_uploads()
        assert Material.objects.get().ready


def test_queries_do_not_grow(api, student_api, topic, django_assert_num_queries):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    course = topic[0].public_id
    urls = [
        (api, f"/api/v1/materials/?course={course}&page_size=100"),
        (api, f"/api/v1/courses/{course}/curriculum/"),
        (student_api, f"/api/v1/learn/courses/{course}/topics/{topic[1].public_id}/"),
    ]

    def measure():
        counts = []
        for client, url in urls:
            with CaptureQueriesContext(connection) as ctx:
                client.get(url)
            counts.append(len(ctx))
        return counts

    def add(n):
        for i in range(n):
            start(api, topic, kind="link", url=f"https://example.com/{i}")

    add(2)
    measure()
    few = measure()
    add(22)
    assert measure() == few


def test_my_courses_tell_archived_and_deleted_apart(student_api, api, topic):
    course = f"/api/v1/courses/{topic[0].public_id}/"
    mine = lambda: student_api.get("/api/v1/learn/courses/").json()["results"][0]  # noqa: E731
    assert mine()["course_status"] == "published"
    assert api.post(f"{course}archive/").status_code == 200
    assert mine()["course_status"] == "archived"
    assert api.delete(course).status_code == 204
    row = mine()
    assert row["course_status"] is None and row["course_id"] is None and row["course_deleted"]
