import copy

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext

from api.views.certificates import BORDERS, CASES, FONTS
from certificates.models import Certificate, CertificateDesign, CertificateImage
from tests.test_api_certificates import mine, theirs

DESIGN = "/api/v1/certificate-design/"
IMAGES = "/api/v1/certificate-images/"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 50


@pytest.fixture(autouse=True)
def media_files(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


def upload(client, kind="seal", name="seal.png", data=PNG):
    return client.post(IMAGES, {"kind": kind, "file": SimpleUploadedFile(name, data)})


def save(client, layout):
    return client.put(DESIGN, layout, format="json")


def with_image(client, image):
    layout = client.get(DESIGN).json()["layout"]
    item = {"type": "image", "x": 10, "y": 10, "w": 30, "h": 30, "image": image}
    return {**layout, "items": [*layout["items"], item]}


def test_ready_made_layouts_can_be_saved_as_they_are(api):
    data = api.get(DESIGN).json()
    assert data["layout"] == data["starters"][0]["layout"]
    for starter in data["starters"]:
        assert save(api, starter["layout"]).status_code == 204
        assert api.get(DESIGN).json()["layout"] == starter["layout"]
    assert CertificateDesign.objects.all_tenants().count() == 1


def test_issued_certificate_has_the_design_and_its_pictures(api, student):
    image = upload(api).json()
    layout = with_image(api, image["id"])
    assert save(api, layout).status_code == 204
    api.post(theirs(student, "issue/"))
    paper = student.get(mine(student, "certificate/")).json()
    assert paper["layout"] == layout
    assert list(paper["images"]) == [image["id"]]
    sent = student.get(paper["images"][image["id"]])
    assert (sent["Content-Type"], b"".join(sent)) == ("image/png", PNG)


def test_issued_certificates_never_change(api, student, make_student):
    other = make_student()
    api.post(theirs(other, "issue/"))  # before the academy made a design
    before = other.get(mine(other, "certificate/")).json()["layout"]
    image = upload(api).json()["id"]
    first = with_image(api, image)
    save(api, first)
    api.post(theirs(student, "issue/"))
    second = {**copy.deepcopy(before), "background": "#abcdef"}
    assert save(api, second).status_code == 204
    assert api.get(DESIGN).json()["layout"] == second
    paper = student.get(mine(student, "certificate/")).json()
    assert paper["layout"] == first
    assert other.get(mine(other, "certificate/")).json()["layout"] == before
    # A removed picture stays on certificates already issued.
    assert api.delete(f"{IMAGES}{image}/").status_code == 204
    assert api.get(IMAGES).json()["count"] == 0
    assert student.get(paper["images"][image]).status_code == 200


def test_removing_pictures(api, tmp_path, django_capture_on_commit_callbacks):
    image = upload(api).json()["id"]
    plain = api.get(DESIGN).json()["layout"]
    save(api, with_image(api, image))
    assert api.delete(f"{IMAGES}{image}/").status_code == 409
    save(api, plain)
    with django_capture_on_commit_callbacks(execute=True):
        assert api.delete(f"{IMAGES}{image}/").status_code == 204
    assert not CertificateImage.objects.all_tenants().exists()
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]
    assert save(api, with_image(api, image)).status_code == 409


def test_only_real_pictures(api):
    assert upload(api).status_code == 201
    assert upload(api, name="a.jpg", data=b"\xff\xd8\xff123").status_code == 201
    assert upload(api, name="a.webp", data=b"RIFF1234WEBP").status_code == 201
    assert upload(api, name="a.svg", data=b"<svg/>").status_code == 409
    assert upload(api, name="a.png", data=b"<script>").status_code == 409
    assert upload(api, data=PNG + b"0" * 5 * 1024 * 1024).status_code == 409
    assert upload(api, kind="other").status_code == 400
    assert api.get(f"{IMAGES}?kind=logo").json()["count"] == 0


def test_bad_designs_are_refused(api):
    good = api.get(DESIGN).json()["layout"]
    for missing in ("{student}", "{course}"):
        items = [i for i in good["items"] if missing not in i.get("text", "")]
        assert save(api, {**good, "items": items}).status_code == 409
    text = good["items"][0]
    bad_items = [
        {"type": "video"}, "x", {**text, "color": "red"}, {**text, "x": "nan"},
        {**text, "type": []}, {**text, "w": 0}, {**text, "text": "x" * 1001},
        {"type": "image", "x": 1, "y": 1, "w": 1, "h": 1, "image": "x"},
    ]  # fmt: skip
    for item in bad_items:
        assert save(api, {**good, "items": [*good["items"], item]}).status_code == 400, item
    for change in (
        {"page": "a3"},
        {"background": "x"},
        {"border": "x"},
        {"border_accent": "x"},
        {"items": [text] * 61},
    ):
        assert save(api, {**good, **change}).status_code == 400, change


def test_fonts_capitals_and_borders(api):
    good = api.get(DESIGN).json()["layout"]
    for border in BORDERS:
        layout = {**good, "border": border, "border_accent": "#c9a227"}
        assert save(api, layout).status_code == 204, border
        assert api.get(DESIGN).json()["layout"] == layout
    for field, values in (("font", FONTS), ("case", CASES)):
        items = [{**good["items"][0], field: v} for v in values]
        layout = {**good, "items": [*good["items"], *items]}
        assert save(api, layout).status_code == 204
        assert api.get(DESIGN).json()["layout"] == layout
        bad = {**good["items"][0], field: "x"}
        assert save(api, {**good, "items": [*good["items"], bad]}).status_code == 400
    # A design from before capitals could be chosen.
    old = {k: v for k, v in good["items"][0].items() if k != "case"}
    assert save(api, {**good, "items": [*good["items"], old]}).status_code == 204


def test_only_the_academy_designs(api, trainer, student):
    layout = api.get(DESIGN).json()["layout"]
    for who in (trainer, student):
        assert who.get(DESIGN).status_code == 403
        assert save(who, layout).status_code == 403
        assert who.get(IMAGES).status_code == 403
        assert upload(who).status_code == 403


def test_academies_are_apart(api, make_academy, api_for, tenant, student):
    image = upload(api).json()["id"]
    layout = with_image(api, image)
    save(api, layout)
    two = make_academy(2)
    other = api_for(two)
    assert other.get(DESIGN).json()["layout"] != layout
    assert other.get(IMAGES).json()["count"] == 0
    assert other.delete(f"{IMAGES}{image}/").status_code == 404
    assert save(other, layout).status_code == 409  # cannot use our picture
    assert save(other, other.get(DESIGN).json()["layout"]).status_code == 204
    assert api.get(DESIGN).json()["layout"] == layout
    with tenant(two):
        assert CertificateDesign.objects.count() == 1
        assert not CertificateImage.objects.exists()
        assert not Certificate.objects.exists()


def test_queries_do_not_grow(api):
    def measure():
        with CaptureQueriesContext(connection) as ctx:
            assert api.get(IMAGES).status_code == 200
        return len(ctx)

    upload(api)
    measure()
    few = measure()
    for _ in range(4):
        upload(api)
    assert measure() == few
