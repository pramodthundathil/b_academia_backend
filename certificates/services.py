import secrets
from pathlib import Path

from django.db import transaction
from django.utils import timezone

from certificates.models import Certificate, CertificateDesign, CertificateImage
from certificates.selectors import certificate_of, current_design, images
from common import audit
from common.exceptions import BusinessError
from courses import files
from enrollments.models import Enrollment
from tenants.models import Academy
from tenants.services import check_limit

MAX_IMAGE = 5 * 1024 * 1024
# How each kind of picture starts.
IMAGE_START = {
    "png": lambda b: b.startswith(b"\x89PNG\r\n\x1a\n"),
    "jpg": lambda b: b.startswith(b"\xff\xd8\xff"),
    "jpeg": lambda b: b.startswith(b"\xff\xd8\xff"),
    "webp": lambda b: b[:4] == b"RIFF" and b[8:12] == b"WEBP",
}


def _locked(enrollment: Enrollment) -> Enrollment:
    """Two people pressing the button together must not issue two."""
    return (
        Enrollment.objects.select_for_update(of=("self",))
        .select_related("student__user", "course", "academy")
        .get(pk=enrollment.pk)
    )


def _hold_design(academy: Academy) -> None:
    """A design must not change, or lose a picture, while it is being used."""
    Academy.objects.select_for_update(no_key=True).get(pk=academy.pk)


@transaction.atomic
def save_design(academy: Academy, *, actor, layout: dict) -> CertificateDesign:
    """Every certificate issued from now on looks like this."""
    _hold_design(academy)
    items = layout["items"]
    words = " ".join(i["text"] for i in items if i["type"] == "text")
    for field, name in (("{student}", "student’s name"), ("{course}", "course name")):
        if field not in words:
            raise BusinessError(f"The certificate must show the {name}. Add a text with {field}.")
    wanted = {i["image"] for i in items if i["type"] == "image"}
    found = list(images().filter(public_id__in=wanted))
    if len(found) != len(wanted):
        raise BusinessError("A picture on this design was removed. Take it off and save again.")
    design = current_design()
    if design and design.certificates.exists():
        design.is_current = False
        design.save()
        design = None
    design = design or CertificateDesign(academy=academy)
    design.layout = layout
    design.save()
    design.images.set(found)
    audit.record("certificate.design_saved", design, actor=actor, academy=academy)
    return design


@transaction.atomic
def add_image(academy: Academy, *, kind: str, upload) -> CertificateImage:
    name = Path(upload.name).name[-200:]
    is_right = IMAGE_START.get(files.extension(name))
    if is_right is None:
        raise BusinessError("Choose a PNG, JPG or WebP picture.")
    if not 0 < upload.size <= MAX_IMAGE:
        raise BusinessError(f"The picture must be smaller than {MAX_IMAGE // 1024**2} MB.")
    data = upload.read()
    if not is_right(data):
        raise BusinessError(f"{name} is damaged, or is not that type of picture.")
    check_limit(academy, "storage", adding=upload.size / files.GB)
    image = CertificateImage.objects.create(
        academy=academy, kind=kind, file_name=name, size=upload.size
    )
    files.write_at(files.path_of(image), 0, data)
    return image


@transaction.atomic
def remove_image(image: CertificateImage) -> None:
    _hold_design(image.academy)
    if image.designs.filter(is_current=True).exists():
        raise BusinessError("This picture is on your certificate. Take it off and save first.")
    if image.designs.exists():
        image.hidden = True
        image.save()
    else:
        image.delete()


@transaction.atomic
def issue(enrollment: Enrollment, *, actor) -> Certificate:
    """The academy decides when a student has earned it; until then nothing can be downloaded."""
    e = _locked(enrollment)
    if not e.course.certificate_enabled:
        raise BusinessError("Certificates are turned off for this course. Edit the course first.")
    _hold_design(e.academy)
    if certificate_of(e):
        raise BusinessError("This student already has a certificate for this course.")
    now = timezone.now()
    certificate = Certificate.objects.create(
        academy=e.academy,
        enrollment=e,
        design=current_design(),
        number=f"CERT-{now.year}-{secrets.token_hex(5).upper()}",
        student_name=e.student.user.full_name,
        course_title=e.course.title,
        issued_at=now,
        issued_by=actor,
    )
    audit.record(
        "certificate.issued",
        certificate,
        actor=actor,
        academy=e.academy,
        after={"student": certificate.student_name, "course": certificate.course_title},
    )
    return certificate


@transaction.atomic
def revoke(enrollment: Enrollment, *, actor, reason: str) -> None:
    """Take back a certificate issued by mistake. A new one can be issued later."""
    certificate = certificate_of(_locked(enrollment))
    if certificate is None:
        raise BusinessError("This student has no certificate for this course.")
    certificate.revoked_at = timezone.now()
    certificate.revoke_reason = reason
    certificate.save()
    audit.record(
        "certificate.revoked",
        certificate,
        actor=actor,
        academy=certificate.academy,
        reason=reason,
    )
