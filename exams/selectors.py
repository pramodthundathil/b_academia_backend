from django.db.models import Count, Exists, OuterRef, Prefetch, Q, Subquery, Sum
from django.utils import timezone

from courses.models import Lesson
from courses.selectors import courses_for, with_trainers
from enrollments.models import Enrollment
from enrollments.selectors import accessible_subject_ids
from exams.models import (
    REATTEND_COOLDOWN,
    REATTEND_COOLDOWN_DAYS,
    Attempt,
    Exam,
    ExamActivity,
    Question,
)

S = Attempt.Status


def with_size(exams):
    """How many questions, for how many marks. Subqueries, so nothing is counted twice."""
    rows = Question.objects.filter(exam=OuterRef("pk")).order_by().values("exam")
    return exams.annotate(
        questions_count=Subquery(rows.annotate(n=Count("id")).values("n")),
        total_marks=Subquery(rows.annotate(n=Sum("marks")).values("n")),
    )


def with_subjects() -> Prefetch:
    return Prefetch("lessons", Lesson.objects.select_related("subject"))


def exams_in_scope(membership):
    return Exam.objects.filter(course__in=courses_for(membership))


def exam_states() -> dict[str, Q]:
    tries = Attempt.objects.filter(exam=OuterRef("pk"))
    return {
        "published": Q(is_published=True),
        "draft": Q(is_published=False),
        "to_mark": Q(Exists(tries.filter(status=S.SUBMITTED))),
        "requests": Q(Exists(tries.filter(status=S.REQUESTED))),
    }


def with_first_subject(exams):
    """An exam can cover several subjects. In a list by subject it stands under the first."""
    subjects = Lesson.objects.filter(exams=OuterRef("pk")).order_by("subject__order", "subject_id")
    return exams.annotate(
        first_subject_order=Subquery(subjects.values("subject__order")[:1]),
        first_subject=Subquery(subjects.values("subject_id")[:1]),
    )


def exams_for(membership):
    """Exams of the courses this person may see, with what is waiting for them."""
    status = "attempts__status"
    return (
        with_size(exams_in_scope(membership))
        .select_related("course")
        .prefetch_related(with_subjects())
        .annotate(
            requests=Count("attempts", filter=Q(**{status: S.REQUESTED})),
            to_mark=Count("attempts", filter=Q(**{status: S.SUBMITTED})),
            taken=Count("attempts", filter=Q(**{f"{status}__in": Attempt.TAKEN})),
        )
        .order_by("created_at", "id")  # counting drops the usual order
    )


def attempts_for(membership):
    return (
        Attempt.objects.filter(exam__course__in=courses_for(membership))
        .select_related("exam__course", "enrollment__student__user")
        .prefetch_related(with_trainers("exam__course__"))
    )


def activities_for(membership, *, exam: Exam | None = None, enrollment: Enrollment | None = None):
    qs = ExamActivity.objects.filter(exam__course__in=courses_for(membership)).select_related(
        "exam", "enrollment__student__user", "actor", "attempt"
    )
    if exam is not None:
        qs = qs.filter(exam=exam)
    if enrollment is not None:
        qs = qs.filter(enrollment=enrollment)
    return qs.order_by("-created_at", "-id")


def student_activities(exam: Exam, enrollment: Enrollment):
    return (
        ExamActivity.objects.filter(exam=exam, enrollment=enrollment)
        .select_related("actor", "attempt")
        .order_by("-created_at", "-id")
    )


# --- for one student -----------------------------------------------------------------
def my_exams(enrollment: Enrollment):
    mine = Attempt.objects.filter(enrollment=enrollment).order_by("-created_at", "-id")
    my_activities = (
        ExamActivity.objects.filter(enrollment=enrollment)
        .select_related("actor", "attempt")
        .order_by("-created_at", "-id")
    )
    qs = with_size(Exam.objects.filter(course_id=enrollment.course_id, is_published=True))
    allowed = accessible_subject_ids(enrollment)
    if allowed is not None:
        blocked_lessons = Lesson.objects.exclude(subject_id__in=allowed)
        qs = qs.filter(lessons__isnull=False).exclude(lessons__in=blocked_lessons).distinct()
    return qs.prefetch_related(
        with_subjects(),
        Prefetch("attempts", queryset=mine, to_attr="mine"),
        Prefetch("activities", queryset=my_activities, to_attr="my_activities"),
    ).order_by("created_at", "id")


def finished_lessons(enrollment: Enrollment) -> dict:
    """Every lesson the student can see, and whether it is finished."""
    from progress.selectors import course_tree, lessons_by_id

    return lessons_by_id(course_tree(enrollment.course, enrollment))


def missing_lessons(exam: Exam, lessons: dict) -> list[dict]:
    """What to finish before this exam opens. Hidden lessons do not hold anyone up."""
    return [
        {"id": x["id"], "title": x["title"], "subject": x["subject"], "state": x["state"]}
        for lesson in exam.lessons.all()
        if (x := lessons.get(lesson.public_id)) and not x["finished"]
    ]


def is_locked(exam: Exam, lessons: dict) -> bool:
    # With every lesson hidden or deleted there is nothing to have completed, so it stays shut.
    visible = any(lesson.public_id in lessons for lesson in exam.lessons.all())
    return not visible or bool(missing_lessons(exam, lessons))


def _latest_unresolved_miss(tries: list[Attempt], taken: list[Attempt]) -> Attempt | None:
    last_taken_id = taken[0].id if taken else None
    for a in tries:
        if a.status == S.MISSED and (last_taken_id is None or a.id > last_taken_id):
            return a
    return None


def status(exam: Exam, enrollment: Enrollment, lessons: dict | None = None) -> dict:
    """Where this student is with this exam, and what they can do next."""
    tries = getattr(exam, "mine", None)
    if tries is None:
        mine = Attempt.objects.filter(exam=exam, enrollment=enrollment)
        tries = list(mine.order_by("-created_at", "-id"))
    activities = getattr(exam, "my_activities", None)
    if activities is None:
        activities = list(student_activities(exam, enrollment))
    if lessons is None:
        lessons = finished_lessons(enrollment)
    taken = [a for a in tries if a.status in Attempt.TAKEN]
    attended = [a for a in tries if a.status in (S.SUBMITTED, S.MARKED)]
    waiting = next((a for a in tries if a.status in Attempt.WAITING), None)
    latest_missed = _latest_unresolved_miss(tries, taken)
    marked = [a for a in taken if a.status == S.MARKED]
    locked = is_locked(exam, lessons)
    now = timezone.now()
    last_attended = max(
        attended,
        key=lambda a: (a.submitted_at or a.started_at or a.created_at, a.id),
        default=None,
    )
    last_attended_at = (
        (last_attended.submitted_at or last_attended.started_at or last_attended.created_at)
        if last_attended
        else None
    )
    reattend_available_at = (
        last_attended_at + REATTEND_COOLDOWN if last_attended_at is not None else None
    )
    in_reattend_cooldown = reattend_available_at is not None and now < reattend_available_at
    reattend_wait_seconds = (
        max(0, int((reattend_available_at - now).total_seconds())) if in_reattend_cooldown else 0
    )
    state = _state(exam, taken, waiting, latest_missed, locked, in_reattend_cooldown, now)
    can_reschedule = state in ("requested", "scheduled", "ready", "declined", "missed")
    can_reattend = (
        last_attended is not None
        and not locked
        and not in_reattend_cooldown
        and state not in ("in_progress", "requested", "scheduled", "ready", "declined", "missed")
    )
    return {
        "state": state,
        "missing": missing_lessons(exam, lessons) if locked else [],
        "can_start": state in ("open", "ready"),
        "can_request": state in ("request", "missed", "declined"),
        "can_reschedule": can_reschedule,
        "can_reattend": can_reattend,
        "reattend_wait_days": REATTEND_COOLDOWN_DAYS,
        "last_attended_at": last_attended_at,
        "reattend_available_at": reattend_available_at,
        "reattend_wait_seconds": reattend_wait_seconds,
        "used": len(taken),
        # The one to show: the sitting under way, else missed, else the last one taken.
        "attempt": waiting or latest_missed or (taken[0] if taken else None),
        "best": max(marked, key=lambda a: a.percent or 0, default=None),
        "last": taken[0] if taken else None,
        "activities": activities,
    }


def _state(
    exam: Exam,
    taken: list,
    waiting: Attempt | None,
    latest_missed: Attempt | None,
    locked: bool,
    in_reattend_cooldown: bool,
    now,
) -> str:
    last = taken[0].status if taken else ""
    if last == S.STARTED:
        return "in_progress"
    if waiting is None and latest_missed is None and last == S.SUBMITTED:
        return "awaiting"
    if waiting is None and latest_missed is None and len(taken) >= exam.max_attempts:
        return "finished"
    if locked:
        return "locked"
    if waiting is None and latest_missed is None and in_reattend_cooldown:
        return "cooldown"
    if not exam.needs_approval:
        return "open"
    if waiting is None:
        return "missed" if latest_missed is not None else "request"
    if waiting.status != S.APPROVED:
        return waiting.status  # requested or declined
    if now < waiting.opens_at:
        return "scheduled"
    return "ready" if now <= waiting.closes_at else "missed"
