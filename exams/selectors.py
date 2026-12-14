from django.db.models import Count, OuterRef, Prefetch, Q, Subquery, Sum
from django.utils import timezone

from courses.models import Lesson
from courses.selectors import courses_for
from enrollments.models import Enrollment
from exams.models import Attempt, Exam, Question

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


def exams_for(membership):
    """Exams of the courses this person may see, with what is waiting for them."""
    status = "attempts__status"
    return (
        with_size(Exam.objects.filter(course__in=courses_for(membership)))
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
    return Attempt.objects.filter(exam__course__in=courses_for(membership)).select_related(
        "exam__course", "enrollment__student__user"
    )


# --- for one student -----------------------------------------------------------------
def my_exams(enrollment: Enrollment):
    mine = Attempt.objects.filter(enrollment=enrollment).order_by("-created_at", "-id")
    return (
        with_size(Exam.objects.filter(course_id=enrollment.course_id, is_published=True))
        .prefetch_related(with_subjects(), Prefetch("attempts", queryset=mine, to_attr="mine"))
        .order_by("created_at", "id")
    )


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


def status(exam: Exam, enrollment: Enrollment, lessons: dict | None = None) -> dict:
    """Where this student is with this exam, and what they can do next."""
    tries = getattr(exam, "mine", None)
    if tries is None:
        mine = Attempt.objects.filter(exam=exam, enrollment=enrollment)
        tries = list(mine.order_by("-created_at", "-id"))
    if lessons is None:
        lessons = finished_lessons(enrollment)
    taken = [a for a in tries if a.status in Attempt.TAKEN]
    waiting = next((a for a in tries if a.status in Attempt.WAITING), None)
    marked = [a for a in taken if a.status == S.MARKED]
    locked = is_locked(exam, lessons)
    state = _state(exam, taken, waiting, locked)
    return {
        "state": state,
        "missing": missing_lessons(exam, lessons) if locked else [],
        "can_start": state in ("open", "ready"),
        "can_request": state in ("request", "missed", "declined"),
        "used": len(taken),
        # The one to show: the sitting under way, else the last one taken.
        "attempt": waiting or (taken[0] if taken else None),
        "best": max(marked, key=lambda a: a.percent or 0, default=None),
        "last": taken[0] if taken else None,
    }


def _state(exam: Exam, taken: list, waiting: Attempt | None, locked: bool) -> str:
    last = taken[0].status if taken else ""
    if last == S.STARTED:
        return "in_progress"
    if last == S.SUBMITTED:
        return "awaiting"
    if len(taken) >= exam.max_attempts:
        return "finished"
    if locked:
        return "locked"
    if not exam.needs_approval:
        return "open"
    if waiting is None:
        return "request"
    if waiting.status != S.APPROVED:
        return waiting.status  # requested or declined
    now = timezone.now()
    if now < waiting.opens_at:
        return "scheduled"
    return "ready" if now <= waiting.closes_at else "missed"
