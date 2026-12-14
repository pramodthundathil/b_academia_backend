"""Lesson files on disk: what is allowed, how they are named, and how they are sent back.

Files sit under MEDIA_ROOT, which has no public address. The only way to read one is a signed
link that expires (docs/02 section 6).
"""

import re
from pathlib import Path

from django.conf import settings
from django.core import signing
from django.db import models
from django.http import FileResponse, HttpResponse
from django.utils.http import content_disposition_header

from common.exceptions import BusinessError

GB = 1024**3
CHUNK = 8 * 1024 * 1024  # size of one upload piece
RANGE = 4 * 1024 * 1024  # most bytes sent per video request, so no worker is held for long
MAX_SIZE = {"recording": 4 * GB, "reference": 200 * 1024 * 1024}
MAX_WORK = 25 * 1024 * 1024  # one file a student hands in
MAX_WORK_FILES = 10
LINK_SALT = "file"
LINK_MAX_AGE = 4 * 60 * 60

VIDEO = {"mp4": "video/mp4", "m4v": "video/mp4", "mov": "video/quicktime", "webm": "video/webm"}
IMAGE = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
    "webp": "image/webp",
}  # fmt: skip
AUDIO = {"mp3": "audio/mpeg", "wav": "audio/wav", "m4a": "audio/mp4"}
# Always sent as plain text, so an uploaded web page can never run inside the app.
TEXT = set(
    "txt md csv log py js jsx ts tsx java c h cpp hpp cs go rb php html css scss json xml yml "
    "yaml toml sql sh kt swift dart r rs ipynb svg vue".split()
)
OFFICE = set("doc docx ppt pptx xls xlsx odt odp ods zip tar gz".split())


def extension(name: str) -> str:
    return Path(name).suffix.lower().lstrip(".")


def viewer(name: str) -> str:
    """How the app shows this file: video, pdf, image, audio or text. Empty means download."""
    ext = extension(name)
    if ext == "pdf":
        return "pdf"
    groups = (("video", VIDEO), ("image", IMAGE), ("audio", AUDIO), ("text", TEXT))
    return next((kind for kind, group in groups if ext in group), "")


def is_allowed(kind: str, name: str) -> bool:
    ext = extension(name)
    if kind == "recording":
        return ext in VIDEO
    return ext == "pdf" or ext in OFFICE or ext in IMAGE or ext in AUDIO or ext in TEXT


def looks_right(name: str, start: bytes) -> bool:
    """Catch a file that is not what its name says, from its first bytes."""
    ext = extension(name)
    if ext == "pdf":
        return b"%PDF" in start[:1024]
    if ext == "webm":
        return start[:4] == b"\x1aE\xdf\xa3"
    if ext in VIDEO:
        return start[4:8] in (b"ftyp", b"moov", b"wide", b"mdat", b"free", b"skip")
    return True


def path_of(material) -> Path:
    return Path(settings.MEDIA_ROOT) / material.key


def write_at(path: Path, offset: int, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "r+b" if path.exists() else "wb") as f:
        f.truncate(offset)  # drop anything left by an interrupted piece
        f.seek(offset)
        f.write(data)


def attach(model, upload, *, owner: dict):
    """Save one file handed in by a student, such as `attach(SubmissionFile, f, owner={...})`."""
    from tenants.services import check_limit

    (parent,) = owner.values()
    name = Path(upload.name).name[-200:]
    if model.objects.filter(**owner).count() >= MAX_WORK_FILES:
        raise BusinessError(f"You can add up to {MAX_WORK_FILES} files.")
    if not is_allowed("reference", name):
        raise BusinessError(f"{name}: this type of file cannot be uploaded here.")
    if not 0 < upload.size <= MAX_WORK:
        raise BusinessError(f"{name} must be between 1 byte and {MAX_WORK // 1024**2} MB.")
    data = upload.read()
    if not looks_right(name, data):
        raise BusinessError(f"{name} is damaged, or is not that type of file.")
    check_limit(parent.academy, "storage", adding=upload.size / GB)
    item = model.objects.create(academy=parent.academy, file_name=name, size=upload.size, **owner)
    write_at(path_of(item), 0, data)
    return item


def link_for(item: models.Model, membership) -> str:
    """`item` is a material, or a file handed in by a student."""
    what = [item._meta.label_lower, str(item.public_id), str(membership.public_id)]
    return f"/api/v1/files/{signing.dumps(what, salt=LINK_SALT)}/"


def read_link(token: str) -> tuple[str, str, str]:
    """(kind, file, membership). Raises BadSignature when the link is wrong or too old."""
    return tuple(signing.loads(token, salt=LINK_SALT, max_age=LINK_MAX_AGE))


def respond(material, request) -> HttpResponse:
    name, path = material.file_name, path_of(material)
    ext, kind = extension(name), viewer(name)
    if kind == "text":
        content_type = "text/plain; charset=utf-8"
    elif kind == "pdf":
        content_type = "application/pdf"
    else:
        known = {**VIDEO, **IMAGE, **AUDIO}
        content_type = known.get(ext, "application/octet-stream")
    size = path.stat().st_size
    wanted = re.fullmatch(r"bytes=(\d*)-(\d*)", request.headers.get("Range", ""))
    if wanted and any(wanted.groups()):
        response = _part(path, size, *wanted.groups(), content_type)
    else:
        response = FileResponse(open(path, "rb"), content_type=content_type)
    attach = "download" in request.GET or not kind
    response["Content-Disposition"] = content_disposition_header(attach, name)
    response["Accept-Ranges"] = "bytes"
    response["Cache-Control"] = "private, max-age=3600"
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "frame-ancestors 'self'"
    response["X-Frame-Options"] = "SAMEORIGIN"
    response["Referrer-Policy"] = "no-referrer"
    return response


def _part(path: Path, size: int, first: str, last: str, content_type: str) -> HttpResponse:
    """One piece of the file. This is what lets people skip around in a video."""
    if first:
        start, end = int(first), int(last) if last else size - 1
    else:
        start, end = max(size - int(last), 0), size - 1
    end = min(end, size - 1, start + RANGE - 1)
    if start > end:
        return HttpResponse(status=416, headers={"Content-Range": f"bytes */{size}"})
    with open(path, "rb") as f:
        f.seek(start)
        data = f.read(end - start + 1)
    response = HttpResponse(data, status=206, content_type=content_type)
    response["Content-Range"] = f"bytes {start}-{end}/{size}"
    return response
