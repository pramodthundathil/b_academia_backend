# ruff: noqa: F811 (fixtures shared with test_api_materials)
"""The picture of a course: landscape only, made small, and seen only by people of the course."""

from io import BytesIO

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image

from common.models import AuditLog
from courses import files
from courses.models import Course, CourseImage
from enrollments.models import Enrollment
from tenants.selectors import current_usage
from tests.test_api_materials import media_files  # noqa: F401

pytestmark = pytest.mark.usefixtures("media_files")


def picture(width=1600, height=900, kind="JPEG", mode="RGB", **extra) -> bytes:
    out = BytesIO()
    Image.new(mode, (width, height)).save(out, kind, **extra)
    return out.getvalue()


def send(api, course, data=None, name="guitar.jpg"):
    body = {"file": SimpleUploadedFile(name, picture() if data is None else data)}
    return api.put(f"/api/v1/courses/{course.public_id}/image/", body, format="multipart")


def opened(client, link) -> Image.Image:
    r = client.get(link)
    assert r.status_code == 200 and r["Content-Type"] == "image/jpeg"
    return Image.open(BytesIO(b"".join(r.streaming_content)))


def sideways() -> Image.Exif:
    exif = Image.Exif()
    exif[0x0112] = 6
    return exif


def test_add_replace_and_remove(api, world, client, tenant, academy):
    url = f"/api/v1/courses/{world.course.public_id}/"
    assert api.get(url).json()["image"] == ""
    first = send(api, world.course).json()["image"]
    assert opened(client, first).size == (960, 540)
    assert api.get("/api/v1/courses/").json()["results"][0]["image"]
    second = send(api, world.course, picture(400, 300, "PNG", "RGBA"), "a.png").json()["image"]
    assert client.get(first).status_code == 404
    assert opened(client, second).size == (400, 300)  # never made larger
    with tenant(academy):
        image = CourseImage.objects.get()
        assert files.path_of(image).stat().st_size == image.size
        assert AuditLog.objects.filter(action="course.image_changed").count() == 2
    assert api.delete(f"{url}image/").json()["image"] == ""
    assert client.get(second).status_code == 404
    assert api.delete(f"{url}image/").status_code == 200


@pytest.mark.parametrize(
    "data, name, says",
    [
        (picture(900, 1600), "a.jpg", "landscape"),
        (picture(800, 800), "a.jpg", "landscape"),
        (picture(1600, 900, exif=sideways()), "a.jpg", "landscape"),  # an upright phone photo
        (picture()[:300], "a.jpg", "damaged"),
        (b"nope", "a.jpg", "damaged"),
        (picture(), "a.svg", "PNG, JPG or WebP"),
    ],
)
def test_other_pictures_are_refused(api, world, tenant, academy, data, name, says):
    r = send(api, world.course, data, name)
    assert r.status_code == 409 and says in r.json()["error"]["message"]
    with tenant(academy):
        assert not CourseImage.objects.exists()


def test_a_photo_turned_to_landscape_is_stored_upright(api, world, client):
    link = send(api, world.course, picture(900, 1600, exif=sideways())).json()["image"]
    assert opened(client, link).size == (960, 540)


def test_too_many_pixels(api, world, monkeypatch):
    monkeypatch.setattr(files, "MAX_PIXELS", 1000)
    assert "too many pixels" in send(api, world.course).json()["error"]["message"]


def test_link_is_the_same_within_the_hour(api, world, monkeypatch):
    send(api, world.course)
    url = f"/api/v1/courses/{world.course.public_id}/"
    now = files.time.time() // files.STEADY * files.STEADY
    links = []
    for after in (0, 3599, 3600):
        monkeypatch.setattr(files.time, "time", lambda after=after: now + after)
        links.append(api.get(url).json()["image"])
    assert links[0] == links[1] != links[2]


def test_who_sees_it(api, student, trainer, world, client, tenant, academy, api_for, make_academy):
    send(api, world.course)
    mine = student.get("/api/v1/learn/courses/").json()["results"][0]["image"]
    page = student.get(f"/api/v1/learn/courses/{world.course.public_id}/").json()["image"]
    taught = trainer.get("/api/v1/courses/").json()["results"][0]["image"]
    for link in (mine, page, taught):
        assert client.get(link).status_code == 200
    assert send(student, world.course).status_code == 403
    for who in ("academy_admin", "student"):
        assert send(api_for(make_academy(f"{who}"), who), world.course).status_code in (403, 404)
    with tenant(academy):
        # My courses still lists one that is unpaid or over, so its picture must open too.
        Enrollment.objects.update(payment_status="pending")
        assert client.get(mine).status_code == 200
        Course.objects.update(status="draft")
        assert client.get(mine).status_code == 404
        Course.objects.update(status="published")
        Enrollment.objects.all().delete()
    assert client.get(mine).status_code == 404


def test_it_counts_as_storage_and_goes_with_the_course(
    api, world, tenant, academy, monkeypatch, django_capture_on_commit_callbacks
):
    monkeypatch.setattr("tenants.selectors.GB", 1024)
    send(api, world.course)
    assert current_usage(academy)["storage"] > 0
    with tenant(academy):
        path = files.path_of(CourseImage.objects.get())
        assert path.exists()
        Course.objects.update(status="draft")
    with django_capture_on_commit_callbacks(execute=True):
        assert api.delete(f"/api/v1/courses/{world.course.public_id}/").status_code == 204
    assert not path.exists()


def test_queries_do_not_grow_with_pictures(api, academy, make_course, student, tenant):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    def count(who, url):
        who.get(url)
        with CaptureQueriesContext(connection) as ctx:
            assert who.get(url).status_code == 200
        return len(ctx)

    lists = [(api, "/api/v1/courses/"), (student, "/api/v1/learn/courses/")]
    few = [count(*x) for x in lists]
    for n in range(4):
        course = make_course(academy, f"Course {n}")
        send(api, course)
        with tenant(academy):
            first = Enrollment.objects.filter(student=student.member).first()
            first.pk, first.public_id, first.course = None, files_id(), course
            first._state.adding = True
            first.save()
    assert [count(*x) for x in lists] == few


def files_id():
    from uuid import uuid4

    return uuid4()
