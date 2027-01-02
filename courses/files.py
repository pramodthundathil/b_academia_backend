"""Lesson files on disk: what is allowed, how they are named, and how they are sent back.

Files sit under MEDIA_ROOT, which has no public address. The only way to read one is a signed
link that expires (docs/02 section 6).
"""

import logging
import os
import re
import time
from io import BytesIO
from pathlib import Path

import pikepdf
from django.conf import settings
from django.core import signing
from django.db import models
from django.http import FileResponse, HttpResponse, StreamingHttpResponse
from django.utils.http import content_disposition_header
from PIL import Image, ImageOps

from common.exceptions import BusinessError

log = logging.getLogger(__name__)
# What a damaged PDF can raise, also when it opens but its parts are not what they should be.
BROKEN_PDF = (pikepdf.PdfError, AttributeError, KeyError, RuntimeError, TypeError, ValueError)

GB = 1024**3
CHUNK = 8 * 1024 * 1024  # size of one upload piece
RANGE = 4 * 1024 * 1024  # most bytes sent per video request, so no worker is held for long
MAX_SIZE = {"recording": 4 * GB, "reference": 200 * 1024 * 1024}
PDF_END = 64 * 1024  # where every complete PDF says where its index is
BIG_PDF = 1024 * 1024  # smaller ones open quickly however they are made
MAX_WORK = 25 * 1024 * 1024  # one file a student hands in
MAX_WORK_FILES = 10
MAX_IMAGE = 5 * 1024 * 1024
MAX_PIXELS = 50_000_000  # a small file can still open into a picture that fills the memory
COURSE_IMAGE_WIDTH = 960  # sharp on a phone and on a course card
SIDEWAYS = (5, 6, 7, 8)  # EXIF orientations that swap width and height
LINK_SALT = "file"
LINK_MAX_AGE = 4 * 60 * 60
STEADY = 60 * 60  # a steady link stays the same for this long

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


# How each kind of picture starts.
IMAGE_START = {
    "png": lambda b: b.startswith(b"\x89PNG\r\n\x1a\n"),
    "jpg": lambda b: b.startswith(b"\xff\xd8\xff"),
    "jpeg": lambda b: b.startswith(b"\xff\xd8\xff"),
    "webp": lambda b: b[:4] == b"RIFF" and b[8:12] == b"WEBP",
}


def read_image(upload) -> tuple[str, bytes]:
    """The name and bytes of a small picture, once it is known to be one."""
    name = Path(upload.name).name[-200:]
    is_right = IMAGE_START.get(extension(name))
    if is_right is None:
        raise BusinessError("Choose a PNG, JPG or WebP picture.")
    if not 0 < upload.size <= MAX_IMAGE:
        raise BusinessError(f"The picture must be smaller than {MAX_IMAGE // 1024**2} MB.")
    data = upload.read()
    if not is_right(data):
        raise BusinessError(f"{name} is damaged, or is not that type of picture.")
    return name, data


def course_image(upload) -> tuple[str, bytes]:
    """A landscape picture, made small enough for lists to load at once."""
    name, data = read_image(upload)
    try:
        with Image.open(BytesIO(data), formats=["PNG", "JPEG", "WEBP"]) as image:
            width, height = image.size
            if width * height > MAX_PIXELS:
                raise BusinessError("The picture has too many pixels. Choose a smaller one.")
            # A phone saves an upright photo on its side, with a note to turn it.
            if image.getexif().get(0x0112) in SIDEWAYS:
                width, height = height, width
            if width <= height:
                raise BusinessError("Choose a landscape picture: wider than it is tall.")
            image.thumbnail((COURSE_IMAGE_WIDTH, COURSE_IMAGE_WIDTH))
            image = ImageOps.exif_transpose(image)
            if image.has_transparency_data:
                image = image.convert("RGBA")
                image = Image.alpha_composite(Image.new("RGBA", image.size, "white"), image)
            out = BytesIO()
            image.convert("RGB").save(out, "JPEG", quality=82, optimize=True, progressive=True)
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as error:
        log.info("Unreadable picture: %s", error)
        raise BusinessError(f"{name} is damaged and cannot be read.") from error
    return f"{Path(name).stem}.jpg", out.getvalue()


def pdf_pages(path: Path, name: str) -> int:
    """How many pages a PDF has. Refuses one that students could not open."""
    pages = 0
    try:
        # A file that was cut short still opens, with pages or their contents missing.
        with path.open("rb") as f:
            f.seek(-min(path.stat().st_size, PDF_END), os.SEEK_END)
            if b"startxref" not in f.read():
                raise ValueError("the end is missing")
        with pikepdf.open(path) as pdf:
            expected = int(pdf.Root.Pages.get("/Count", 0))
            if len(pdf.pages) >= expected:
                pages = len(pdf.pages)
    except pikepdf.PasswordError as error:
        raise BusinessError(f"{name} has a password. Remove the password and try again.") from error
    except BROKEN_PDF as error:
        log.info("Unreadable PDF: %s", error)
    if not pages:
        raise BusinessError(f"{name} is damaged and cannot be read.")
    return pages


def gather_index(path: Path, pages: int) -> int:
    """Put a large PDF's list of pages in one place, and return the new size. No page changes.

    Many PDFs keep that list in pieces all over the file. The reader would then have to fetch
    something for every page of the book before it could show the first one.
    """
    size = path.stat().st_size
    if size < BIG_PDF:
        return size
    new = path.with_name(f"{path.name}.new")
    try:
        with pikepdf.open(path) as pdf:
            form = pdf.Root.get("/AcroForm")
            is_signed = form is not None and int(form.get("/SigFlags", 0)) & 1
            # Rewriting would break a digital signature, or the owner's limits on printing.
            if is_signed or pdf.is_encrypted:
                return size
            pdf.save(
                new,
                object_stream_mode=pikepdf.ObjectStreamMode.generate,
                stream_decode_level=pikepdf.StreamDecodeLevel.none,
            )
        with pikepdf.open(new) as pdf:
            if len(pdf.pages) != pages:
                return size
        size = new.stat().st_size
        new.replace(path)
    except (*BROKEN_PDF, OSError) as error:
        log.warning("A PDF was kept as it came, because rewriting it failed: %s", error)
    finally:
        new.unlink(missing_ok=True)
    return size


def path_of(material) -> Path:
    return Path(settings.MEDIA_ROOT) / material.key


def write_at(path: Path, offset: int, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "r+b" if path.exists() else "wb") as f:
        f.truncate(offset)  # drop anything left by an interrupted piece
        f.seek(offset)
        f.write(data)


def attach(model, upload, *, owner: dict, most: int = MAX_WORK_FILES, **extra):
    """Save one file that belongs to a record, such as `attach(SubmissionFile, f, owner={...})`.
    `extra` is saved with it."""
    from tenants.services import check_limit

    (parent,) = owner.values()
    name = Path(upload.name).name[-200:]
    if model.objects.filter(**owner).count() >= most:
        raise BusinessError(f"You can add up to {most} files.")
    if not is_allowed("reference", name):
        raise BusinessError(f"{name}: this type of file cannot be uploaded here.")
    if not 0 < upload.size <= MAX_WORK:
        raise BusinessError(f"{name} must be between 1 byte and {MAX_WORK // 1024**2} MB.")
    data = upload.read()
    if not looks_right(name, data):
        raise BusinessError(f"{name} is damaged, or is not that type of file.")
    check_limit(parent.academy, "storage", adding=upload.size / GB)
    item = model.objects.create(
        academy=parent.academy, file_name=name, size=upload.size, **owner, **extra
    )
    write_at(path_of(item), 0, data)
    return item


def delete_files(items) -> None:
    """Call once the records are gone for good."""
    for item in items:
        path_of(item).unlink(missing_ok=True)


class SteadySigner(signing.TimestampSigner):
    """Signs with the start of the current hour."""

    def timestamp(self) -> str:
        return signing.b62_encode(int(time.time()) // STEADY * STEADY)


def link_for(item: models.Model, membership, *, steady: bool = False) -> str:
    """`item` is a material, or a file handed in by a student. A steady link does not change each
    time it is asked for, so a picture in a list is not downloaded again and again."""
    what = [item._meta.label_lower, str(item.public_id), str(membership.public_id)]
    signer = SteadySigner if steady else signing.TimestampSigner
    return f"/api/v1/files/{signer(salt=LINK_SALT).sign_object(what)}/"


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
    most = RANGE if kind in ("video", "audio") else size
    wanted = re.fullmatch(r"bytes=(\d*)-(\d*)", request.headers.get("Range", ""))
    if wanted and any(wanted.groups()):
        response = _part(path, size, *wanted.groups(), content_type, most)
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


def _pieces(path: Path, start: int, length: int):
    with open(path, "rb") as f:
        f.seek(start)
        while length > 0 and (data := f.read(min(length, 256 * 1024))):
            length -= len(data)
            yield data


def _part(path: Path, size: int, first: str, last: str, content_type: str, most: int):
    """One piece of the file. This is what lets people skip around in a video, and open a large
    book without downloading all of it. A video player asks again when it gets less than it
    wanted; the book reader does not, so it always gets everything it asked for."""
    if first:
        start, end = int(first), int(last) if last else size - 1
    else:
        start, end = max(size - int(last), 0), size - 1
    end = min(end, size - 1, start + most - 1)
    if start > end:
        return HttpResponse(status=416, headers={"Content-Range": f"bytes */{size}"})
    length = end - start + 1
    data = _pieces(path, start, length)
    if length <= RANGE:
        response = HttpResponse(b"".join(data), status=206, content_type=content_type)
    else:
        response = StreamingHttpResponse(data, status=206, content_type=content_type)
        response["Content-Length"] = str(length)
    response["Content-Range"] = f"bytes {start}-{end}/{size}"
    return response
