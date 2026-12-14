from django.db.models import Count, Exists, OuterRef, Prefetch, Q

from assignments.models import Assignment, Submission
from assignments.services import is_closed
from courses.selectors import courses_for
from enrollments.selectors import accessible_subject_ids

S = Submission.Status


def assignments_for(membership):
    """Assignments of the courses this person may see, with how many are waiting to be marked."""
    return (
        Assignment.objects.filter(subject__course__in=courses_for(membership))
        .select_related("subject__course", "lesson")
        .annotate(
            handed_in=Count("submissions", filter=Q(submissions__status__in=Submission.HANDED_IN)),
            to_mark=Count("submissions", filter=Q(submissions__status=S.SUBMITTED)),
        )
        .order_by(*Assignment._meta.ordering)  # counting drops the usual order
    )


def submissions_for(membership):
    """Work students have handed in. Drafts are private to the student."""
    return (
        Submission.objects.filter(assignment__subject__course__in=courses_for(membership))
        .exclude(status=S.DRAFT)
        .select_related("assignment__subject__course", "enrollment__student__user", "graded_by")
    )


def my_assignments(enrollment, show: str = ""):
    """Every assignment of the course, filtered to subjects the student has access to."""
    mine = Submission.objects.filter(enrollment=enrollment)
    found = Assignment.objects.filter(
        subject__course_id=enrollment.course_id, subject__is_published=True, is_published=True
    )
    allowed = accessible_subject_ids(enrollment)
    if allowed is not None:
        found = found.filter(subject_id__in=allowed)
    found = found.select_related("subject", "lesson").prefetch_related(
        Prefetch("submissions", queryset=mine, to_attr="mine")
    )
    done = Exists(mine.filter(assignment=OuterRef("pk"), status__in=Submission.HANDED_IN))
    if show == "done":
        found = found.filter(done)
    elif show == "todo":
        found = found.exclude(done)
    return found


def state(assignment: Assignment) -> str:
    """For one student: needs `mine`, from `my_assignments`."""
    mine = assignment.mine[0] if assignment.mine else None
    if mine and mine.status != S.DRAFT:
        return mine.status
    if is_closed(assignment):
        return "closed"
    return "draft" if mine else "todo"
