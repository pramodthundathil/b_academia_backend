# ruff: noqa: F811 (fixtures shared with test_api_materials)
"""PDF books: checking uploads, status, cover, replacing, the page a student reached, and who may
open the file itself."""

import io
from datetime import timedelta

import pikepdf
import pytest
from django.utils import timezone

from common.models import AuditLog
from courses import files
from courses.models import Material, MaterialCover
from enrollments.models import Enrollment
from rbac.models import Membership
from tests.test_api_materials import (  # noqa: F401
    MP4,
    PDF,
    make_pdf,
    make_topic,
    media_files,
    put,
    start,
    student_api,
    topic,
    trainer_api,
    upload,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 40


def url(book, step="") -> str:
    return f"/api/v1/materials/{book['id']}/{step}"


def learn(book, step="") -> str:
    return f"/api/v1/learn/materials/{book['id']}/{step}"


@pytest.fixture
def book(api, topic):
    return upload(api, topic, data=make_pdf(100))


def refused(api, topic, data, name="notes.pdf") -> str:
    pk = start(api, topic, name, len(data)).json()["id"]
    r = put(api, pk, data)
    assert r.status_code == 409, r.json()
    return r.json()["error"]["message"]


# --- uploading -----------------------------------------------------------------
def test_pages_and_size_are_known_after_upload(api, topic, book):
    row = api.get("/api/v1/materials/?view=pdf").json()["results"][0]
    assert (row["page_count"], row["status"], row["course"]) == (100, "published", "Violin")
    assert row["size"] > 0 and row["course_id"] == str(topic[0].public_id)


def scattered(**save) -> bytes:
    """A large PDF whose page records lie far apart, which is slow to open over a network."""
    mode = pikepdf.ObjectStreamMode.disable
    return make_pdf(40, noise=40_000, object_stream_mode=mode, **save)


def stored(api, topic, data) -> tuple[Material, bytes]:
    pk = upload(api, topic, data=data)["id"]
    m = Material.objects.all_tenants().get(public_id=pk)
    path = files.path_of(m)
    assert m.ready and m.page_count == 40
    assert m.size == m.received == path.stat().st_size
    assert not list(path.parent.glob("*.new"))
    return m, path.read_bytes()


def test_the_page_list_of_a_large_pdf_is_gathered(api, topic):
    data = scattered()
    assert len(data) > files.BIG_PDF and data.count(b"/Type /Page ") == 40
    _, after = stored(api, topic, data)
    assert b"/Type /Page " not in after  # they are inside one compressed block now
    with pikepdf.open(io.BytesIO(data)) as old, pikepdf.open(io.BytesIO(after)) as new:
        for a, b in zip(old.pages, new.pages, strict=True):
            assert a.Contents.read_bytes() == b.Contents.read_bytes()
            assert a.obj.Noise.read_bytes() == b.obj.Noise.read_bytes()


def test_a_pdf_that_cannot_be_rewritten_is_kept(api, topic, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("no")

    data = scattered()
    monkeypatch.setattr(pikepdf.Pdf, "save", fail)
    assert stored(api, topic, data)[1] == data


def test_signed_and_protected_pdfs_are_kept(api, topic):
    with pikepdf.open(io.BytesIO(scattered())) as pdf:
        pdf.Root.AcroForm = pikepdf.Dictionary(Fields=[], SigFlags=3)
        out = io.BytesIO()
        pdf.save(out)
    assert stored(api, topic, out.getvalue())[1] == out.getvalue()
    protected = scattered(encryption=pikepdf.Encryption(owner="b", user=""))
    assert stored(api, topic, protected)[1] == protected


def test_unreadable_pdfs_are_refused(api, topic):
    assert "damaged" in refused(api, topic, b"%PDF-1.7 " + b"x" * 91)
    assert "damaged" in refused(api, topic, PDF[: len(PDF) // 8])
    plain = make_pdf(40, object_stream_mode=pikepdf.ObjectStreamMode.disable)
    assert "damaged" in refused(api, topic, plain[: len(plain) // 2])  # cut short
    assert "not that type" in refused(api, topic, b"MZ" + b"\0" * 80)
    locked = make_pdf(encryption=pikepdf.Encryption(owner="b", user="a"))
    assert "password" in refused(api, topic, locked)
    assert api.get("/api/v1/materials/").json()["count"] == 0


def test_details_can_be_given_at_upload(api, topic):
    r = start(api, topic, title="Scales", description="For beginners", status="draft")
    row = r.json()
    assert (row["title"], row["description"]) == ("Scales", "For beginners")
    assert row["status"] == "draft"


# --- status --------------------------------------------------------------------
@pytest.mark.parametrize("status", ["draft", "archived"])
def test_students_see_only_published_books(api, student_api, topic, book, client, status):
    base = f"/api/v1/learn/courses/{topic[0].public_id}/"
    link = student_api.get(learn(book)).json()["link"]
    assert client.get(link).status_code == 200
    api.patch(url(book), {"is_required": True}, format="json")
    assert student_api.get(base).json()["total"] == 1

    assert api.patch(url(book), {"status": status}, format="json").json()["status"] == status
    assert student_api.get(learn(book)).status_code == 404
    assert student_api.post(learn(book, "read/"), {"page": 2}, format="json").status_code == 404
    assert student_api.get(f"{base}topics/{topic[1].public_id}/").json()["materials"] == []
    assert client.get(link).status_code == 404  # a link given out before
    assert student_api.get(base).json()["total"] == 0  # and it holds nobody up

    found = api.get(f"/api/v1/materials/?status={status}").json()["results"]
    assert client.get(found[0]["link"]).status_code == 200  # staff can still read it


def test_recordings_have_no_status(api, topic):
    video = upload(api, topic, "class.mp4", MP4, "recording")
    assert api.patch(url(video), {"status": "draft"}, format="json").status_code == 409


# --- cover ---------------------------------------------------------------------
def set_cover(api, book, data=PNG, name="cover.png"):
    from django.core.files.uploadedfile import SimpleUploadedFile

    body = {"file": SimpleUploadedFile(name, data)}
    return api.put(url(book, "cover/"), body, format="multipart")


def test_cover(api, student_api, book, client, tenant, academy):
    assert set_cover(api, book, b"nope").status_code == 409
    assert set_cover(api, book, name="cover.svg").status_code == 409
    assert set_cover(student_api, book).status_code == 403
    first = set_cover(api, book).json()["cover"]
    assert b"".join(client.get(first).streaming_content) == PNG
    second = set_cover(api, book, PNG + b"2").json()["cover"]
    assert client.get(first).status_code == 404
    assert client.get(student_api.get(learn(book)).json()["cover"]).status_code == 200
    with tenant(academy):
        assert MaterialCover.objects.count() == 1
    api.patch(url(book), {"status": "draft"}, format="json")
    assert client.get(second).status_code == 200
    assert api.delete(url(book, "cover/")).json()["cover"] == ""


# --- replacing -----------------------------------------------------------------
def test_replacing_keeps_the_book_and_its_readers(
    api, student_api, book, client, tenant, academy, media_files,
    django_capture_on_commit_callbacks,
):  # fmt: skip
    student_api.post(learn(book, "read/"), {"page": 35}, format="json")
    new = make_pdf(20)
    body = {"file_name": "second.pdf", "size": len(new)}
    r = api.post(url(book, "replace/"), body, format="json")
    assert r.status_code == 201
    before = student_api.get(learn(book)).json()
    assert before["page_count"] == 100  # the old one until the new one is complete
    with django_capture_on_commit_callbacks(execute=True):
        assert put(api, r.json()["id"], new).json()["ready"]
    after = student_api.get(learn(book)).json()
    assert (after["page_count"], after["file_name"]) == (20, "second.pdf")
    assert after["progress"]["position"] == 35  # the reader opens the last page there is
    assert b"".join(client.get(after["link"]).streaming_content) == new
    with tenant(academy):
        assert Material.objects.count() == 1
    assert len([p for p in media_files.rglob("*") if p.is_file()]) == 1
    assert AuditLog.objects.filter(action="material.replaced").count() == 1


def test_a_bad_replacement_changes_nothing(api, trainer_api, topic, book, client):
    bad = b"%PDF-1.7 " + b"x" * 91
    body = {"file_name": "bad.pdf", "size": len(bad)}
    assert trainer_api.post(url(book, "replace/"), body, format="json").status_code == 403
    pk = api.post(url(book, "replace/"), body, format="json").json()["id"]
    assert put(api, pk, bad).status_code == 409
    assert api.delete(f"/api/v1/materials/{pk}/").status_code == 204
    row = api.get("/api/v1/materials/").json()["results"][0]
    assert row["page_count"] == 100 and client.get(row["link"]).status_code == 200
    word = {"file_name": "notes.docx", "size": 10}
    assert api.post(url(book, "replace/"), word, format="json").status_code == 409


# --- reading -------------------------------------------------------------------
def test_page_and_percent_are_saved_for_each_student(
    student_api, api_for, academy, topic, book, make_member, tenant
):
    from enrollments.services import enroll

    read = lambda who, **body: who.post(learn(book, "read/"), body, format="json").json()  # noqa: E731
    assert student_api.get(learn(book)).json()["progress"] is None
    assert read(student_api, page=35)["position"] == 35
    back = read(student_api, page=10, seconds=30)
    assert (back["position"], back["percent"]) == (10, 35)  # the furthest they got
    assert read(student_api, seconds=5)["position"] == 10
    assert read(student_api, page=500)["position"] == 100
    assert student_api.post(learn(book, "read/"), {"page": 0}, format="json").status_code == 400

    other = make_member(academy, "student")
    with tenant(academy):
        enroll(academy, actor=other.user, student=other, course=topic[0],
               plan=topic[0].plans.get())  # fmt: skip
    assert read(api_for(academy, other), page=4)["percent"] == 4
    assert student_api.get(learn(book)).json()["progress"]["position"] == 100


def test_the_app_is_told_where_the_reader_is(student_api, book):
    assert student_api.get(learn(book)).json()["app_url"].endswith(f"/app/books/{book['id']}")


# --- who gets the file ----------------------------------------------------------
def test_the_file_is_checked_on_every_request(
    student_api, api, topic, book, client, tenant, academy
):
    link = student_api.get(learn(book)).json()["link"]
    part = {"Range": "bytes=0-99"}
    assert client.get(link, headers=part).status_code == 206
    with tenant(academy):
        Enrollment.objects.update(access_expires_at=timezone.now() - timedelta(minutes=1))
    assert client.get(link, headers=part).status_code == 404
    with tenant(academy):
        Enrollment.objects.update(access_expires_at=timezone.now() + timedelta(days=1))
    assert client.get(link, headers=part).status_code == 206
    with tenant(academy):
        Enrollment.objects.all().delete()
    assert client.get(link, headers=part).status_code == 404


def test_other_people_are_refused(
    student_api, trainer_api, api_for, academy, make_academy, topic, book, client, tenant,
):  # fmt: skip
    assert client.get(learn(book)).status_code == 401
    assert api_for(academy, "student").get(learn(book)).status_code == 403
    two = make_academy(2)
    for who in ("student", "academy_admin"):
        stranger = api_for(two, who)
        assert stranger.get(learn(book)).status_code == 404
        assert stranger.patch(url(book), {"title": "x"}, format="json").status_code in (403, 404)
        assert stranger.post(
            url(book, "replace/"), {"file_name": "a.pdf", "size": 9}, format="json"
        ).status_code in (403, 404)
        assert set_cover(stranger, book).status_code in (403, 404)
    with tenant(two):
        assert not Material.objects.exists() and not MaterialCover.objects.exists()

    link = trainer_api.get("/api/v1/materials/").json()["results"][0]["link"]
    assert client.get(link).status_code == 200
    with tenant(academy):
        Membership.objects.get(pk=trainer_api.member.pk).coursetrainer_set.all().delete()
    assert client.get(link).status_code == 404  # no longer teaches this course


def test_a_large_part_of_a_book_is_sent_whole(api, topic, client, monkeypatch):
    from courses import files

    monkeypatch.setattr(files, "RANGE", 1000)
    data = make_pdf(100)
    upload(api, topic, data=data)
    link = api.get("/api/v1/materials/").json()["results"][0]["link"]
    r = client.get(link, headers={"Range": "bytes=10-6009"})
    assert r.status_code == 206 and r["Content-Length"] == "6000"
    assert b"".join(r.streaming_content) == data[10:6010]


def test_queries_do_not_grow_with_covers(api, topic, book):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    def count():
        with CaptureQueriesContext(connection) as ctx:
            api.get("/api/v1/materials/?view=pdf&page_size=100")
        return len(ctx)

    set_cover(api, book)
    count()
    few = count()
    for _ in range(5):
        set_cover(api, upload(api, topic))
    assert count() == few


def test_counting_pages_of_older_uploads(api, topic, tenant, academy):
    from django.core.management import call_command

    upload(api, topic)
    with tenant(academy):
        Material.objects.update(page_count=0)
        call_command("count_pdf_pages")
        assert Material.objects.get().page_count == 3
