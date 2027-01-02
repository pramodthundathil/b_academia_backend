from django.db.models import Exists, OuterRef

from certificates import layouts
from certificates.models import (
    Certificate,
    CertificateDesign,
    CertificateImage,
    PaperKind,
    PaperRequest,
)
from courses.files import link_for
from courses.selectors import with_trainers
from enrollments.models import Enrollment
from enrollments.selectors import enrollments_for
from progress.selectors import with_progress


def certificate_of(enrollment: Enrollment, kind: str = PaperKind.CERTIFICATE) -> Certificate | None:
    """The certificate or score card this student holds now, if the academy has issued one."""
    held = Certificate.objects.filter(enrollment=enrollment, kind=kind, revoked_at=None)
    return held.select_related("academy__branding", "design").first()


def papers_of(enrollment: Enrollment) -> dict[str, dict]:
    """For each kind: what the student holds, and a request that still matters."""
    held = {c.kind: c for c in Certificate.objects.filter(enrollment=enrollment, revoked_at=None)}
    asked = PaperRequest.objects.filter(enrollment=enrollment)
    latest = {r.kind: r for r in asked.order_by("kind", "-created_at", "-id").distinct("kind")}
    papers = {}
    for kind in PaperKind.values:
        paper, request = held.get(kind), latest.get(kind)
        if request and (
            request.status == PaperRequest.Status.APPROVED
            # Said no, and issued one later all the same.
            or (paper and request.decided_at and request.decided_at <= paper.issued_at)
        ):
            request = None
        papers[kind] = {"held": paper, "request": request}
    return papers


def paper_requests_for(membership):
    """What students asked for, in the courses this person may see."""
    return (
        PaperRequest.objects.filter(enrollment__in=enrollments_for(membership))
        .select_related("enrollment__student__user", "enrollment__course", "academy")
        .prefetch_related(with_trainers("enrollment__course__"))
    )


def current_design(kind: str = PaperKind.CERTIFICATE) -> CertificateDesign | None:
    return CertificateDesign.objects.filter(kind=kind, is_current=True).first()


def images():
    """What the academy can put on its certificate."""
    return CertificateImage.objects.filter(hidden=False)


def printed(
    design: CertificateDesign | None, academy, membership, kind: str = PaperKind.CERTIFICATE
) -> dict:
    """A layout, and links this person can use to load its pictures."""
    if design is None:
        return {"layout": layouts.default(kind, academy.branding.primary_color), "images": {}}
    pictures = {str(i.public_id): link_for(i, membership) for i in design.images.all()}
    return {"layout": design.layout, "images": pictures}


def _cards(enrollments):
    held = Certificate.objects.filter(
        enrollment=OuterRef("pk"), kind=PaperKind.CERTIFICATE, revoked_at=None
    )
    return with_progress(enrollments).annotate(has_certificate=Exists(held))


def score_cards_for(membership):
    """Score cards a member of staff may see: trainers, only of the courses they teach."""
    return _cards(enrollments_for(membership)).order_by("-created_at", "-id")


def my_score_cards(membership):
    """A student's own. These stay open after access to the course has ended."""
    mine = Enrollment.objects.filter(student=membership).exclude(course__status="draft")
    return _cards(mine.select_related("student__user", "course", "plan"))
