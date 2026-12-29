"""What a student has done, and what is open to them (docs/11 section 3)."""

from django.db.models import Count, F, Max, Prefetch, Q

from assignments.models import Assignment, Submission
from courses.models import Course, Lesson, Material, Subject, Topic
from enrollments.models import Enrollment
from enrollments.selectors import accessible_subject_ids, subject_access_map
from exams.models import Attempt, Exam
from progress.models import LessonUnlock, MaterialProgress

# What counts towards finishing a course.
REQUIRED = {
    "ready": True,
    "status": Material.Status.PUBLISHED,
    "is_required": True,
    "topic__is_required": True,
    "topic__is_published": True,
    "topic__lesson__is_published": True,
    "topic__lesson__subject__is_published": True,
}
DONE = Q(
    progress__completed_at__isnull=False,
    **{f"progress__material__{field}": value for field, value in REQUIRED.items()},
)


def percent(done: int, total: int) -> int:
    return done * 100 // total if total else 0


def required_counts(course_ids) -> dict[int, int]:
    """How many things each course asks a student to watch or read."""
    rows = Material.objects.filter(course__in=course_ids, **REQUIRED).values("course")
    return dict(rows.annotate(n=Count("id")).order_by().values_list("course", "n"))


def required_counts_by_subject(course_ids) -> dict[tuple[int, int], int]:
    rows = Material.objects.filter(course__in=course_ids, **REQUIRED).values(
        "course", "topic__lesson__subject"
    )
    return {
        (course_id, subject_id): n
        for course_id, subject_id, n in rows.annotate(n=Count("id"))
        .order_by()
        .values_list("course", "topic__lesson__subject", "n")
    }


def required_total(
    enrollment: Enrollment,
    course_totals: dict[int, int],
    subject_totals: dict[tuple[int, int], int],
) -> int:
    if enrollment.access_scope == Enrollment.AccessScope.COURSE:
        return course_totals.get(enrollment.course_id, 0)
    allowed = accessible_subject_ids(enrollment) or set()
    return sum(subject_totals.get((enrollment.course_id, sid), 0) for sid in allowed)


def with_progress(enrollments):
    return enrollments.annotate(
        done=Count("progress", filter=DONE), last_active=Max("progress__last_seen_at")
    )


def history(enrollment: Enrollment):
    return MaterialProgress.objects.filter(
        enrollment=enrollment, material__ready=True
    ).select_related("material__topic__lesson__subject")


def has_progress(item: Subject | Lesson | Topic | Assignment | Exam) -> bool:
    """Has any student done work that deleting this would lose?"""
    if isinstance(item, Assignment):
        return Submission.objects.filter(assignment=item).exists()
    if isinstance(item, Exam):
        return Attempt.objects.filter(exam=item, started_at__isnull=False).exists()
    if isinstance(item, Subject) and Submission.objects.filter(assignment__subject=item).exists():
        return True
    path = {Topic: "topic", Lesson: "topic__lesson", Subject: "topic__lesson__subject"}
    return MaterialProgress.objects.filter(**{f"material__{path[type(item)]}": item}).exists()


def lessons_by_id(tree: dict) -> dict:
    """Every lesson a student can see, with the name of its subject."""
    return {
        lesson["id"]: {**lesson, "subject": subject["title"]}
        for subject in tree["subjects"]
        for lesson in subject["lessons"]
    }


def course_tree(course: Course, enrollment: Enrollment) -> dict:
    """The whole course for one student: what is done, what is open and what is locked."""
    items = Material.objects.filter(ready=True, status=Material.Status.PUBLISHED)
    items = items.order_by("created_at", "id")
    items = items.only("id", "topic_id", "kind", "is_required", "title", "public_id", "ready")
    subjects = Subject.objects.filter(course=course, is_published=True)
    is_subject_scoped = enrollment.access_scope == Enrollment.AccessScope.SUBJECTS
    sa_map = subject_access_map(enrollment) if is_subject_scoped else {}
    if is_subject_scoped:
        subjects = subjects.filter(pk__in=sa_map)
    subjects = subjects.prefetch_related(
        Prefetch("lessons", queryset=Lesson.objects.filter(is_published=True)),
        Prefetch("lessons__topics", queryset=Topic.objects.filter(is_published=True)),
        Prefetch("lessons__topics__materials", queryset=items),
    )
    seen = dict(
        MaterialProgress.objects.filter(enrollment=enrollment).values_list(
            "material_id", "completed_at"
        )
    )
    unlocked = set(
        LessonUnlock.objects.filter(enrollment=enrollment).values_list("lesson_id", flat=True)
    )
    tree = []
    for s in subjects:
        if is_subject_scoped:
            sa = sa_map[s.pk]
            if not sa.has_access or enrollment.status != Enrollment.Status.ACTIVE:
                tree.append(
                    {
                        "id": s.public_id,
                        "title": s.title,
                        "description": s.description,
                        "is_sequential": s.is_sequential,
                        "has_access": False,
                        "payment_status": sa.payment_status,
                        "subject_access_id": str(sa.public_id),
                        "amount": str(sa.amount),
                        "done": 0,
                        "total": 0,
                        "percent": 0,
                        "lessons_done": 0,
                        "lessons": [],
                    }
                )
                continue
            node = _subject(s, seen, unlocked)
            node.update(
                {
                    "has_access": True,
                    "payment_status": sa.payment_status,
                    "subject_access_id": str(sa.public_id),
                }
            )
            tree.append(node)
        else:
            node = _subject(s, seen, unlocked)
            node.update(
                {
                    "has_access": enrollment.has_access,
                    "payment_status": enrollment.payment_status,
                }
            )
            tree.append(node)
    done, total = _sum(tree)
    return {
        "subjects": tree,
        "done": done,
        "total": total,
        "percent": percent(done, total),
        "next": _next(tree, enrollment),
    }


def _sum(nodes: list[dict]) -> tuple[int, int]:
    return sum(n["done"] for n in nodes), sum(n["total"] for n in nodes)


def _subject(subject: Subject, seen: dict, unlocked: set) -> dict:
    lessons, before = [], None
    for lesson in subject.lessons.all():
        waiting = subject.is_sequential and before is not None and not before["finished"]
        locked = waiting and lesson.pk not in unlocked
        before = _lesson(lesson, seen, locked, before)
        lessons.append(before)
    done, total = _sum(lessons)
    return {
        "id": subject.public_id,
        "title": subject.title,
        "description": subject.description,
        "is_sequential": subject.is_sequential,
        "done": done,
        "total": total,
        "percent": percent(done, total),
        "lessons_done": sum(x["state"] == "completed" for x in lessons),
        "lessons": lessons,
    }


def _lesson(lesson: Lesson, seen: dict, locked: bool, before: dict | None) -> dict:
    topics = [_topic(t, seen, locked) for t in lesson.topics.all()]
    done, total = _sum(topics)
    started = any(t["state"] in ("completed", "in_progress") for t in topics)
    return {
        "id": lesson.public_id,
        "title": lesson.title,
        "description": lesson.description,
        "state": _state(done, total, started, locked),
        "locked_by": before["title"] if locked else "",
        # A lesson with nothing to do never holds up the one after it, unless it is locked.
        "finished": done == total and not locked,
        "done": done,
        "total": total,
        "percent": percent(done, total),
        "topics": topics,
    }


def _topic(topic: Topic, seen: dict, locked: bool) -> dict:
    materials = list(topic.materials.all())
    required = [m for m in materials if m.is_required] if topic.is_required else []
    done = sum(seen.get(m.pk) is not None for m in required)
    videos = sum(m.kind == Material.Kind.RECORDING for m in materials)
    started = any(m.pk in seen for m in materials)
    return {
        "id": topic.public_id,
        "title": topic.title,
        "is_required": topic.is_required,
        "minutes": topic.duration_minutes,
        "videos": videos,
        "files": len(materials) - videos,
        "state": _state(done, len(required), started, locked),
        "done": done,
        "total": len(required),
    }


def _state(done: int, total: int, started: bool, locked: bool) -> str:
    if locked:
        return "locked"
    if total and done == total:
        return "completed"
    return "in_progress" if started else "open"


def _next(tree: list[dict], enrollment: Enrollment) -> dict | None:
    """Where "Continue" goes: the unfinished video watched last, or else the next open topic."""
    places = {
        t["id"]: {"subject": s["title"], "lesson": x["title"], "topic": t["title"], "id": t["id"]}
        for s in tree
        for x in s["lessons"]
        if x["state"] != "locked"
        for t in x["topics"]
    }
    last = (
        history(enrollment)
        .filter(completed_at=None, material__kind=Material.Kind.RECORDING)
        .annotate(topic=F("material__topic__public_id"))
        .filter(topic__in=places)
        .first()
    )
    if last:
        return {**places[last.topic], "video": last.material.title, "position": last.position}
    waiting = (
        t["id"]
        for s in tree
        for x in s["lessons"]
        for t in x["topics"]
        if x["state"] != "locked" and t["done"] < t["total"]
    )
    found = next(waiting, None)
    return {**places[found], "video": "", "position": 0} if found else None


def find_topic(tree: dict, topic_id) -> tuple[dict, dict] | tuple[None, None]:
    """(lesson, topic) from a course tree."""
    for subject in tree["subjects"]:
        for lesson in subject["lessons"]:
            for topic in lesson["topics"]:
                if topic["id"] == topic_id:
                    return lesson, topic
    return None, None
