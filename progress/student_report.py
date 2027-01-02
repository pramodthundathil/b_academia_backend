"""One student over all of their courses, for the academy and for trainers.

Everything takes the enrolments the reader may see, from `student_enrollments`, so a trainer never
gets anything from a course they do not teach.
"""

from django.db.models import (
    Avg,
    Count,
    DateTimeField,
    Exists,
    F,
    IntegerField,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce

from assignments.models import Submission
from enrollments.models import Enrollment, Payment, SubjectAccess
from enrollments.selectors import accessible_subject_ids, enrollment_states, enrollments_for
from exams.models import Attempt
from live.models import LiveAttendance, LiveClass
from progress import selectors
from progress.models import MaterialProgress

ABSENT = "absent"


def student_enrollments(membership, student):
    return enrollments_for(membership).filter(student=student).order_by("-created_at", "-id")


def course_rows(enrollments) -> list[dict]:
    """How far the student is in each course. `enrollments` need `with_progress`."""
    ids = [e.course_id for e in enrollments if e.course_id is not None]
    totals = selectors.required_counts(ids)
    by_subject = selectors.required_counts_by_subject(ids)
    rows = []
    for e in enrollments:
        if e.course is None:  # deleted: what was kept of it
            kept = e.scorecard_snapshot or {}
            done, total = kept.get("done", 0), kept.get("total", 0)
        else:
            total = selectors.required_total(e, totals, by_subject)
            done = min(e.done, total)  # a subject they lost no longer counts
        rows.append(
            {
                "id": e.public_id,
                "course": e.course.title if e.course else e.course_title,
                "course_id": e.course.public_id if e.course else None,
                "status": e.status,
                "starts_at": e.starts_at,
                "access_expires_at": e.access_expires_at,
                "last_active": e.last_active,
                "done": done,
                "total": total,
                "percent": selectors.percent(done, total),
            }
        )
    return rows


def activity(enrollments):
    """What the student watched and opened in every course, latest first."""
    return MaterialProgress.objects.filter(
        enrollment__in=enrollments.order_by(), material__ready=True
    ).select_related("material__course", "material__topic__lesson__subject")


def attendance(enrollments):
    """Classes that have ended and that the student came to, or could have: with `result`,
    `joined_at`, `left_at` and `seconds`. The rule is that of the course report
    (`liveclass.selectors.classes_held`)."""
    enrollments = list(enrollments)  # a student is in a handful of courses
    expected = Q(pk__in=[])
    for e in enrollments:
        mine = Q(course_id=e.course_id, ended_at__gte=e.starts_at)
        allowed = accessible_subject_ids(e)
        if allowed is not None:
            mine &= Q(lesson__subject_id__in=allowed)
        expected |= mine
    shown = Q(lesson__is_published=True, lesson__subject__is_published=True)
    shown &= Q(topic=None) | Q(topic__is_published=True)
    came = LiveAttendance.objects.filter(
        live_class=OuterRef("pk"), enrollment__in=[e.pk for e in enrollments]
    ).order_by("-joined_at", "-id")

    def of(field, output=None):
        return Subquery(came.values(field)[:1], output_field=output)

    return (
        LiveClass.objects.filter(status=LiveClass.Status.ENDED)
        .filter(Exists(came) | (expected & shown))
        .select_related("course", "lesson__subject")
        .annotate(
            result=Coalesce(of("status"), Value(ABSENT)),
            joined_at=of("joined_at", DateTimeField()),
            left_at=of("left_at", DateTimeField()),
            seconds=Coalesce(of("duration_seconds", IntegerField()), 0),
        )
        .order_by("-ended_at", "-id")
    )


# --- the numbers at the top -----------------------------------------------------------
def progress_totals(enrollments) -> dict:
    found = list(selectors.with_progress(enrollments))
    rows = course_rows(found)
    done, total = sum(r["done"] for r in rows), sum(r["total"] for r in rows)
    time = MaterialProgress.objects.filter(enrollment__in=found).aggregate(
        watched=Coalesce(Sum("watched_seconds"), 0.0), read=Coalesce(Sum("reading_seconds"), 0)
    )
    return {
        "courses": len(rows),
        "done": done,
        "total": total,
        "percent": selectors.percent(done, total),
        "seconds": round(time["watched"] + time["read"]),
        "last_active": max((r["last_active"] for r in rows if r["last_active"]), default=None),
    }


def exam_totals(enrollments) -> dict:
    status = Attempt.Status
    marked = Q(status=status.MARKED, max_score__gt=0)
    found = (
        Attempt.objects.filter(enrollment__in=enrollments.order_by())
        .order_by()
        .aggregate(
            taken=Count("pk", filter=Q(status__in=[status.SUBMITTED, status.MARKED])),
            marked=Count("pk", filter=marked),
            # The same as `Attempt.passed`.
            passed=Count(
                "pk",
                filter=marked & Q(score__gte=F("max_score") * F("exam__pass_percentage") / 100),
            ),
            to_mark=Count("pk", filter=Q(status=status.SUBMITTED)),
            missed=Count("pk", filter=Q(status=status.MISSED)),
            average=Avg(F("score") * 100 / F("max_score"), filter=marked),
        )
    )
    return {**found, "average": None if found["average"] is None else int(found["average"])}


def assignment_totals(enrollments) -> dict:
    status = Submission.Status
    return (
        Submission.objects.filter(enrollment__in=enrollments.order_by())
        .order_by()
        .aggregate(
            handed_in=Count("pk", filter=Q(status__in=Submission.HANDED_IN)),
            marked=Count("pk", filter=Q(status=status.GRADED)),
            to_mark=Count("pk", filter=Q(status=status.SUBMITTED)),
            returned=Count("pk", filter=Q(status=status.RETURNED)),
            late=Count("pk", filter=~Q(status=status.DRAFT) & Q(is_late=True)),
        )
    )


def attendance_totals(enrollments) -> dict:
    status = LiveAttendance.Status
    found = (
        attendance(enrollments)
        .order_by()
        .aggregate(
            held=Count("pk"),
            present=Count("pk", filter=Q(result=status.PRESENT)),
            left_early=Count("pk", filter=Q(result=status.LEFT_EARLY)),
            missed=Count("pk", filter=Q(result=ABSENT)),
            time=Coalesce(Sum("seconds"), 0),
        )
    )
    found["seconds"] = found.pop("time")  # named apart from the column it adds up
    return found


def fee_totals(enrollments) -> dict:
    """What was paid, and what is still to be paid for places that are open."""
    mine = enrollments.order_by()
    paid = Payment.objects.filter(enrollment__in=mine).aggregate(
        paid=Coalesce(Sum("amount"), Value(0), output_field=Payment._meta.get_field("amount")),
        payments=Count("pk"),
    )
    pending = Enrollment.PaymentStatus.PENDING
    courses = mine.filter(
        status=Enrollment.Status.ACTIVE,
        access_scope=Enrollment.AccessScope.COURSE,
        payment_status=pending,
    ).aggregate(due=Sum("plan__price"))
    subjects = SubjectAccess.objects.filter(
        enrollment__in=mine.filter(
            status=Enrollment.Status.ACTIVE, access_scope=Enrollment.AccessScope.SUBJECTS
        ),
        payment_status=pending,
    ).aggregate(due=Sum("amount"))
    return {
        "paid": str(paid["paid"]),
        "payments": paid["payments"],
        "due": str((courses["due"] or 0) + (subjects["due"] or 0)),
        "unpaid": mine.filter(enrollment_states()["unpaid"]).count(),
    }
