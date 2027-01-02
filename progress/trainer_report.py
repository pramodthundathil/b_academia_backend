"""One trainer: their courses, classes, students, marking and what they did, for the academy.

`courses` is always what `taught_by` gives: the courses of the trainer that the reader may see.
"""

from django.db.models import Avg, Count, DurationField, ExpressionWrapper, F, Q, Sum

from assignments.models import Assignment, Submission
from common.models import AuditLog
from courses.models import Material
from courses.selectors import courses_for, with_counts
from enrollments.models import Enrollment, SubjectAccess
from enrollments.selectors import enrollments_for
from exams.models import Attempt, Exam, Question
from live.models import LiveAttendance, LiveClass
from progress import selectors
from progress.models import MaterialProgress

ACTIVE = Enrollment.Status.ACTIVE
# What ?area= of the audit log can ask for: how the names of its actions begin.
AREAS = {
    "classes": ["live_class."],
    "exams": ["exam.", "question."],
    "assignments": ["assignment.", "submission."],
    "content": ["course.", "subject.", "lesson.", "topic.", "material."],
}


def taught_by(reader, trainer):
    return courses_for(reader).filter(coursetrainer__trainer=trainer)


def _by(field: str, rows) -> dict[int, int]:
    return dict(rows.order_by().values(field).annotate(n=Count("pk")).values_list(field, "n"))


def progress_by_course(course_ids) -> dict[int, tuple[int, int]]:
    """For each course, what its active students finished, and what they all have to finish."""
    active = Enrollment.objects.filter(course__in=course_ids, status=ACTIVE)
    scope = Enrollment.AccessScope
    whole = _by("course", active.filter(access_scope=scope.COURSE))
    parts = (
        SubjectAccess.objects.filter(enrollment__in=active.filter(access_scope=scope.SUBJECTS))
        .exclude(payment_status=SubjectAccess.PaymentStatus.PENDING)
        .order_by()
        .values("enrollment__course", "subject")
        .annotate(n=Count("pk"))
        .values_list("enrollment__course", "subject", "n")
    )
    totals = selectors.required_counts(course_ids)
    by_subject = selectors.required_counts_by_subject(course_ids)
    required = {f"material__{field}": value for field, value in selectors.REQUIRED.items()}
    done = _by(
        "enrollment__course",
        MaterialProgress.objects.filter(
            enrollment__in=active, completed_at__isnull=False, **required
        ),
    )
    wanted = {c: totals.get(c, 0) * n for c, n in whole.items()}
    for course, subject, n in parts:
        wanted[course] = wanted.get(course, 0) + by_subject.get((course, subject), 0) * n
    return {c: (min(done.get(c, 0), total), total) for c, total in wanted.items()}


def course_rows(courses, trainer) -> list[dict]:
    """A page of `with_counts` courses, with the numbers of each."""
    ids = [c.pk for c in courses]
    progress = progress_by_course(ids)
    held = _by(
        "course",
        LiveClass.objects.filter(
            course__in=ids, host=trainer.user_id, status=LiveClass.Status.ENDED
        ),
    )
    work = _by(
        "assignment__subject__course",
        Submission.objects.filter(
            assignment__subject__course__in=ids, status=Submission.Status.SUBMITTED
        ),
    )
    exams = _by(
        "exam__course",
        Attempt.objects.filter(exam__course__in=ids, status=Attempt.Status.SUBMITTED),
    )
    return [
        {
            "id": c.public_id,
            "title": c.title,
            "status": c.status,
            "students": c.students,
            "percent": selectors.percent(*progress.get(c.pk, (0, 0))),
            "classes_held": held.get(c.pk, 0),
            "to_mark": work.get(c.pk, 0) + exams.get(c.pk, 0),
        }
        for c in courses
    ]


def courses(taught):
    return with_counts(taught).order_by("title", "id")


def students(reader, taught):
    """Every active place in the trainer's courses, with progress."""
    return selectors.with_progress(enrollments_for(reader).filter(course__in=taught, status=ACTIVE))


# --- the numbers at the top -----------------------------------------------------------
def course_totals(taught) -> dict:
    return taught.order_by().aggregate(
        total=Count("pk"), published=Count("pk", filter=Q(status="published"))
    )


def student_totals(taught) -> dict:
    active = Enrollment.objects.filter(course__in=taught, status=ACTIVE)
    progress = progress_by_course(list(taught.order_by().values_list("pk", flat=True)))
    done = sum(d for d, _ in progress.values())
    total = sum(t for _, t in progress.values())
    people = active.aggregate(n=Count("student", distinct=True))["n"]
    return {"total": people, "percent": selectors.percent(done, total)}


def class_totals(reader, trainer) -> dict:
    """Classes this trainer gives: the one who starts a class becomes its host."""
    status = LiveClass.Status
    mine = LiveClass.objects.filter(host=trainer.user_id, course__in=courses_for(reader))
    length = ExpressionWrapper(F("ended_at") - F("started_at"), output_field=DurationField())
    found = mine.order_by().aggregate(
        total=Count("pk"),
        ended=Count("pk", filter=Q(status=status.ENDED)),
        live=Count("pk", filter=Q(status=status.LIVE)),
        upcoming=Count("pk", filter=Q(status=status.SCHEDULED)),
        cancelled=Count("pk", filter=Q(status=status.CANCELLED)),
        taught=Sum(length, filter=Q(status=status.ENDED)),
    )
    taught = found.pop("taught")
    came = LiveAttendance.objects.filter(live_class__in=mine.filter(status=status.ENDED)).count()
    return {
        **found,
        "seconds": round(taught.total_seconds()) if taught else 0,
        "average_attendance": round(came / found["ended"], 1) if found["ended"] else None,
    }


def assignment_totals(taught, trainer) -> dict:
    work = Submission.objects.filter(assignment__subject__course__in=taught).order_by()
    return {
        "total": Assignment.objects.filter(subject__course__in=taught).count(),
        **work.aggregate(
            to_mark=Count("pk", filter=Q(status=Submission.Status.SUBMITTED)),
            marked_by_trainer=Count(
                "pk", filter=Q(status=Submission.Status.GRADED, graded_by=trainer.user_id)
            ),
        ),
    }


def exam_totals(taught, trainer) -> dict:
    sittings = Attempt.objects.filter(exam__course__in=taught).order_by()
    status = Attempt.Status
    found = sittings.aggregate(
        to_mark=Count("pk", filter=Q(status=status.SUBMITTED)),
        requests=Count("pk", filter=Q(status=status.REQUESTED)),
        marked_by_trainer=Count("pk", filter=Q(status=status.MARKED, marked_by=trainer.user_id)),
        average=Avg(
            F("score") * 100 / F("max_score"), filter=Q(status=status.MARKED, max_score__gt=0)
        ),
    )
    average = found["average"]
    return {
        "total": Exam.objects.filter(course__in=taught).count(),
        **found,
        "average": None if average is None else int(average),
    }


def file_totals(reader, trainer) -> dict:
    kind = Material.Kind
    return (
        Material.objects.filter(
            ready=True, uploaded_by=trainer.user_id, course__in=courses_for(reader)
        )
        .order_by()
        .aggregate(total=Count("pk"), videos=Count("pk", filter=Q(kind=kind.RECORDING)))
    )


# --- audit log ------------------------------------------------------------------------
def audit_log(trainer, area: str = ""):
    """What the trainer did in this academy, latest first. Entries without an academy, such as
    a changed password, are about the person's own account and stay out."""
    rows = AuditLog.objects.filter(academy=trainer.academy_id, actor=trainer.user_id)
    if area in AREAS:
        match = Q()
        for start in AREAS[area]:
            match |= Q(action__startswith=start)
        rows = rows.filter(match)
    return rows


def audit_labels(rows) -> dict[str, str]:
    """Names for what the log knows only by number: work, sittings and questions."""
    ids: dict[str, list[str]] = {}
    for row in rows:
        ids.setdefault(row.object_type, []).append(row.object_id)
    people = ("enrollment__student__user",)
    named = {}
    if found := ids.get("assignments.submission"):
        work = Submission.objects.filter(public_id__in=found)
        for s in work.select_related("assignment", *people):
            named[str(s.public_id)] = f"{s.assignment.title}, {s.enrollment.student.user.full_name}"
    if found := ids.get("exams.attempt"):
        for a in Attempt.objects.filter(public_id__in=found).select_related("exam", *people):
            named[str(a.public_id)] = f"{a.exam.title}, {a.enrollment.student.user.full_name}"
    if found := ids.get("exams.question"):
        for q in Question.objects.filter(public_id__in=found).select_related("exam"):
            named[str(q.public_id)] = f"{q.exam.title}, {q}"
    return named
