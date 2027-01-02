import secrets

from django.db import transaction
from django.utils import timezone

from certificates.models import (
    Certificate,
    CertificateDesign,
    CertificateImage,
    PaperKind,
    PaperRequest,
)
from certificates.selectors import certificate_of, current_design, images
from common import audit
from common.exceptions import BusinessError
from courses import files
from enrollments.models import Enrollment
from exams import grades
from notifications import events
from tenants.models import Academy
from tenants.services import check_limit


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
def save_design(
    academy: Academy, *, actor, layout: dict, kind: str = PaperKind.CERTIFICATE
) -> CertificateDesign:
    """Every certificate, or score card, issued from now on looks like this."""
    _hold_design(academy)
    items = layout["items"]
    words = " ".join(i["text"] for i in items if i["type"] == "text")
    for field, name in (("{student}", "student’s name"), ("{course}", "course name")):
        if field not in words:
            what = PaperKind(kind).label.lower()
            raise BusinessError(f"The {what} must show the {name}. Add a text with {field}.")
    tables = sum(i["type"] == "table" for i in items)
    if kind == PaperKind.SCORECARD and tables != 1:
        raise BusinessError("The score card must have one table of marks.")
    if kind == PaperKind.CERTIFICATE and tables:
        raise BusinessError("Only a score card can have a table of marks.")
    wanted = {i["image"] for i in items if i["type"] == "image"}
    found = list(images().filter(public_id__in=wanted))
    if len(found) != len(wanted):
        raise BusinessError("A picture on this design was removed. Take it off and save again.")
    design = current_design(kind)
    if design and design.certificates.exists():
        design.is_current = False
        design.save()
        design = None
    design = design or CertificateDesign(academy=academy, kind=kind)
    design.layout = layout
    design.save()
    design.images.set(found)
    audit.record(f"{kind}.design_saved", design, actor=actor, academy=academy)
    return design


@transaction.atomic
def add_image(academy: Academy, *, kind: str, upload) -> CertificateImage:
    name, data = files.read_image(upload)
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
        raise BusinessError("This picture is on a design you use. Take it off and save first.")
    if image.designs.exists():
        image.hidden = True
        image.save()
    else:
        image.delete()


def _marks_now(enrollment: Enrollment) -> dict:
    """What a score card says today, small enough to keep with it."""
    from api.views.exams import marks_of
    from progress.selectors import percent, required_counts, with_progress

    if enrollment.course is None:
        found = enrollment.scorecard_snapshot or {}  # kept when the course was deleted
        progress = found.get("percent", 0)
    else:
        found = marks_of(enrollment)
        done = with_progress(Enrollment.objects.filter(pk=enrollment.pk)).get().done
        total = required_counts([enrollment.course_id]).get(enrollment.course_id, 0)
        progress = percent(done, total)
    return {
        "exams": [
            {
                "title": e["title"],
                "subjects": e["subjects"],
                "total_marks": float(e["total_marks"] or 0),
                "status": e["status"],
                "passed": e["result"]["passed"] if e["result"] else None,
                "score": e["score"],
            }
            for e in found.get("exams", [])
        ],
        "assignments": [
            {"title": s["title"], "score": grades.result(s["marks"], s["out_of"])}
            for s in found.get("assignments", [])
        ],
        "totals": found.get("totals") or {"exams": None, "assignments": None, "all": None},
        "progress": progress,
    }


def _check_offered(enrollment: Enrollment, kind: str) -> None:
    if kind == PaperKind.CERTIFICATE and not (
        enrollment.course and enrollment.course.certificate_enabled
    ):
        raise BusinessError("Certificates are turned off for this course.")


@transaction.atomic
def request_paper(enrollment: Enrollment, *, kind: str, note: str = "") -> PaperRequest:
    """A student asks. A score card can be asked for again, as marks change after it is issued."""
    e = _locked(enrollment)
    _check_offered(e, kind)
    if kind == PaperKind.CERTIFICATE and certificate_of(e):
        raise BusinessError("You already have a certificate for this course.")
    open_ones = PaperRequest.objects.filter(enrollment=e, kind=kind, status="requested")
    if open_ones.exists():
        raise BusinessError("You have already asked. Your academy will answer soon.")
    request = PaperRequest.objects.create(academy=e.academy, enrollment=e, kind=kind, note=note)
    events.paper_requested(request)
    return request


@transaction.atomic
def decide_request(request: PaperRequest, *, actor, approve: bool, reply: str = "") -> None:
    """Approving issues the paper at once, and that is what the student is told."""
    e = _locked(request.enrollment)
    request.refresh_from_db()
    if request.status != PaperRequest.Status.REQUESTED:
        raise BusinessError("This request has already been answered.")
    if approve:
        issue(e, actor=actor, kind=request.kind, reply=reply)
        return
    _close(request, PaperRequest.Status.DECLINED, actor=actor, reply=reply)
    audit.record(
        f"{request.kind}.request_declined",
        request,
        actor=actor,
        academy=e.academy,
        reason=reply,
    )
    events.paper_declined(request)


def _close(request: PaperRequest, status: str, *, actor, reply: str) -> None:
    request.status = status
    request.reply = reply
    request.decided_at = timezone.now()
    request.decided_by = actor
    request.save()


@transaction.atomic
def issue(
    enrollment: Enrollment, *, actor, kind: str = PaperKind.CERTIFICATE, reply: str = ""
) -> Certificate:
    """The academy decides when a student has earned it; until then nothing can be downloaded.
    A request that was waiting for it is approved."""
    e = _locked(enrollment)
    _check_offered(e, kind)
    _hold_design(e.academy)
    held = certificate_of(e, kind)
    now = timezone.now()
    if held and kind == PaperKind.CERTIFICATE:
        raise BusinessError("This student already has a certificate for this course.")
    if held:  # a newer score card, with today's marks, takes its place
        held.revoked_at = now
        held.revoke_reason = "Replaced by a newer score card"
        held.save()
    prefix = "CERT" if kind == PaperKind.CERTIFICATE else "SCORE"
    paper = Certificate.objects.create(
        academy=e.academy,
        enrollment=e,
        kind=kind,
        design=current_design(kind),
        number=f"{prefix}-{now.year}-{secrets.token_hex(5).upper()}",
        student_name=e.student.user.full_name,
        course_title=e.course.title if e.course else e.course_title,
        marks=_marks_now(e) if kind == PaperKind.SCORECARD else None,
        issued_at=now,
        issued_by=actor,
    )
    waiting = PaperRequest.objects.filter(enrollment=e, kind=kind, status="requested").first()
    if waiting:
        _close(waiting, PaperRequest.Status.APPROVED, actor=actor, reply=reply)
    audit.record(
        f"{kind}.issued",
        paper,
        actor=actor,
        academy=e.academy,
        after={"student": paper.student_name, "course": paper.course_title},
    )
    events.paper_issued(paper, note=reply)
    return paper


@transaction.atomic
def revoke(
    enrollment: Enrollment, *, actor, reason: str, kind: str = PaperKind.CERTIFICATE
) -> None:
    """Take back one issued by mistake. A new one can be issued later."""
    paper = certificate_of(_locked(enrollment), kind)
    if paper is None:
        what = PaperKind(kind).label.lower()
        raise BusinessError(f"This student has no {what} for this course.")
    paper.revoked_at = timezone.now()
    paper.revoke_reason = reason
    paper.save()
    audit.record(f"{kind}.revoked", paper, actor=actor, academy=paper.academy, reason=reason)
