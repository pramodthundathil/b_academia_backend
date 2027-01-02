from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from assignments.models import Assignment, Submission, SubmissionFile
from common import audit
from common.exceptions import BusinessError
from common.richtext import has_text
from courses import files
from courses.models import Subject
from courses.services import MAX_ITEMS
from notifications import events


@transaction.atomic
def create_assignment(subject: Subject, *, actor, **data) -> Assignment:
    Subject.objects.select_for_update().get(pk=subject.pk)
    if Assignment.objects.filter(subject=subject).count() >= MAX_ITEMS:
        raise BusinessError(f"You can add up to {MAX_ITEMS} assignments to a subject.")
    made = Assignment.objects.create(
        academy_id=subject.academy_id, subject=subject, created_by=actor, **data
    )
    after = {"subject": subject.title, **audit.snapshot(made, ["max_marks", "due_at"])}
    audit.record("assignment.created", made, actor=actor, academy=made.academy, after=after)
    return made


def is_closed(assignment: Assignment) -> bool:
    """Past its due date, with late work not accepted."""
    due = assignment.due_at
    return due is not None and not assignment.allow_late and timezone.now() > due


def open_submission(assignment: Assignment, enrollment) -> Submission:
    """The student's own work, locked, while they may still change it."""
    Submission.objects.get_or_create(
        assignment=assignment,
        enrollment=enrollment,
        defaults={"academy_id": enrollment.academy_id},
    )
    mine = Submission.objects.select_for_update().get(assignment=assignment, enrollment=enrollment)
    if mine.status in Submission.HANDED_IN:
        raise BusinessError("You have already handed this in.")
    # Work that was sent back may always be handed in again.
    if mine.status == Submission.Status.DRAFT and is_closed(assignment):
        raise BusinessError("The due date has passed.")
    return mine


@transaction.atomic
def save_work(assignment: Assignment, enrollment, *, text: str, hand_in: bool) -> Submission:
    mine = open_submission(assignment, enrollment)
    kind = Assignment.Answer
    mine.text = "" if assignment.answer_type == kind.FILE else text
    if hand_in:
        typed, attached = has_text(mine.text), mine.files.exists()
        if assignment.answer_type == kind.TEXT and not typed:
            raise BusinessError("Type your answer first.")
        if assignment.answer_type == kind.FILE and not attached:
            raise BusinessError("Add a file first.")
        if not typed and not attached:
            raise BusinessError("Type your answer or add a file first.")
        now = timezone.now()
        sent_back = mine.status == Submission.Status.RETURNED
        if not sent_back:  # doing it again at the trainer's request is not late
            mine.is_late = assignment.due_at is not None and now > assignment.due_at
        mine.status = Submission.Status.SUBMITTED
        mine.submitted_at = now
    mine.save()
    if hand_in:
        events.assignment_handed_in(mine, again=sent_back)
    return mine


@transaction.atomic
def add_file(assignment: Assignment, enrollment, upload) -> SubmissionFile:
    if assignment.answer_type == Assignment.Answer.TEXT:
        raise BusinessError("Type your answer. This assignment does not take files.")
    mine = open_submission(assignment, enrollment)
    return files.attach(SubmissionFile, upload, owner={"submission": mine})


@transaction.atomic
def remove_file(assignment: Assignment, enrollment, file_id) -> None:
    mine = open_submission(assignment, enrollment)
    SubmissionFile.objects.filter(submission=mine, public_id=file_id).delete()


@transaction.atomic
def grade(submission: Submission, *, actor, marks: Decimal, feedback: str) -> Submission:
    s = (
        Submission.objects.select_for_update(of=("self",))
        .select_related("assignment")
        .get(pk=submission.pk)
    )
    if s.status not in Submission.HANDED_IN:
        raise BusinessError("This has not been handed in.")
    if not 0 <= marks <= s.assignment.max_marks:
        raise BusinessError(f"Give between 0 and {s.assignment.max_marks} marks.")
    before = audit.snapshot(s, ["marks", "status"])
    old = (s.status, s.marks, s.feedback)
    s.marks, s.feedback, s.status = marks, feedback, Submission.Status.GRADED
    s.graded_by, s.graded_at = actor, timezone.now()
    s.save()
    after = audit.snapshot(s, ["marks", "status"])
    audit.record("submission.graded", s, actor=actor, academy=s.academy, before=before, after=after)
    if old != (s.status, s.marks, s.feedback):  # not for pressing Save twice
        events.assignment_marked(s, again=old[0] == Submission.Status.GRADED)
    return s


@transaction.atomic
def send_back(submission: Submission, *, actor, feedback: str) -> Submission:
    s = Submission.objects.select_for_update().get(pk=submission.pk)
    if s.status not in Submission.HANDED_IN:
        raise BusinessError("This has not been handed in.")
    s.status, s.feedback, s.marks = Submission.Status.RETURNED, feedback, None
    s.graded_by, s.graded_at = actor, timezone.now()
    s.save()
    audit.record("submission.returned", s, actor=actor, academy=s.academy, reason=feedback)
    events.assignment_sent_back(s)
    return s
