from django.db.models import Exists, OuterRef

from certificates import layouts
from certificates.models import Certificate, CertificateDesign, CertificateImage
from courses.files import link_for
from enrollments.models import Enrollment
from enrollments.selectors import enrollments_for
from progress.selectors import with_progress


def certificate_of(enrollment: Enrollment) -> Certificate | None:
    """The certificate this student holds now, if the academy has issued one."""
    held = Certificate.objects.filter(enrollment=enrollment, revoked_at=None)
    return held.select_related("academy__branding", "design").first()


def current_design() -> CertificateDesign | None:
    return CertificateDesign.objects.filter(is_current=True).first()


def images():
    """What the academy can put on its certificate."""
    return CertificateImage.objects.filter(hidden=False)


def printed(design: CertificateDesign | None, academy, membership) -> dict:
    """A layout, and links this person can use to load its pictures."""
    if design is None:
        return {"layout": layouts.standard(academy.branding.primary_color), "images": {}}
    pictures = {str(i.public_id): link_for(i, membership) for i in design.images.all()}
    return {"layout": design.layout, "images": pictures}


def _cards(enrollments):
    held = Certificate.objects.filter(enrollment=OuterRef("pk"), revoked_at=None)
    return with_progress(enrollments).annotate(has_certificate=Exists(held))


def score_cards_for(membership):
    """Score cards a member of staff may see: trainers, only of the courses they teach."""
    return _cards(enrollments_for(membership)).order_by("-created_at", "-id")


def my_score_cards(membership):
    """A student's own. These stay open after access to the course has ended."""
    mine = Enrollment.objects.filter(student=membership).exclude(course__status="draft")
    return _cards(mine.select_related("student__user", "course", "plan"))
