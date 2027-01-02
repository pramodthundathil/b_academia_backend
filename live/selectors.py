from collections import defaultdict
from datetime import timedelta

from django.db.models import Case, Count, Q, Value, When
from django.utils import timezone

from courses.models import Course, Lesson, Material
from courses.selectors import courses_for
from enrollments.models import Enrollment
from enrollments.selectors import accessible_subject_ids, has_subject_access
from live.models import LiveClass
from progress.models import LessonUnlock, MaterialProgress
from progress.selectors import REQUIRED, course_tree, lessons_by_id

# Newest added first. Ids only go up, so the primary key index does the sorting.
NEWEST_FIRST = "-id"
# A class not started this long after its time is no longer shown as coming.
LATE = timedelta(hours=3)


def live_classes_in_scope(membership):
    return LiveClass.objects.filter(course__in=courses_for(membership))


def live_class_states() -> dict[str, Q]:
    states = {str(s): Q(status=s) for s in LiveClass.Status}
    return {**states, "recorded": Q(recording__ready=True)}


def live_classes_for(membership):
    """Live classes in courses this trainer/staff member may view."""
    return (
        live_classes_in_scope(membership)
        .select_related(
            "academy",
            "course",
            "lesson__subject",
            "topic",
            "host",
            "created_by",
            "recording",
        )
        .annotate(
            attended_count=Count("attendances"),
            present_count=Count("attendances", filter=Q(attendances__status="present")),
        )
        # Must be explicit: Django drops Meta.ordering from a query with a Count.
        .order_by(NEWEST_FIRST)
    )


def course_live_classes(course: Course):
    return LiveClass.objects.filter(course=course).select_related(
        "academy",
        "course",
        "lesson__subject",
        "topic",
        "host",
        "created_by",
        "recording",
    )


def student_live_classes(enrollment: Enrollment):
    """Published live classes in an enrolled student's course (for accessible subjects)."""
    qs = (
        course_live_classes(enrollment.course)
        .filter(lesson__is_published=True, lesson__subject__is_published=True)
        .exclude(topic__is_published=False)
    )
    allowed = accessible_subject_ids(enrollment)
    if allowed is not None:
        qs = qs.filter(lesson__subject_id__in=allowed)
    return qs


def for_topic(live_classes, topic_id):
    """The classes of a topic, and those given for the whole of its lesson."""
    return live_classes.filter(
        Q(topic__public_id=topic_id) | Q(topic=None, lesson__topics__public_id=topic_id)
    )


def to_join_or_watch(live_classes):
    """Classes a student can still use: running now, then coming, then recorded."""
    recorded = Q(recording__ready=True, recording__status=Material.Status.PUBLISHED)
    return live_classes.filter(
        Q(status=LiveClass.Status.LIVE)
        | Q(status=LiveClass.Status.SCHEDULED, scheduled_at__gte=timezone.now() - LATE)
        | Q(recorded, status=LiveClass.Status.ENDED)
    ).order_by(
        Case(
            When(status=LiveClass.Status.LIVE, then=Value(0)),
            When(status=LiveClass.Status.SCHEDULED, then=Value(1)),
            default=Value(2),
        ),
        "-scheduled_at",
        "-id",
    )


def upcoming(live_classes):
    """Running now, then the soonest. Those whose time passed without a start come last."""
    soon = Q(status=LiveClass.Status.SCHEDULED, scheduled_at__gte=timezone.now() - LATE)
    return live_classes.filter(
        status__in=[LiveClass.Status.LIVE, LiveClass.Status.SCHEDULED]
    ).order_by(
        Case(
            When(status=LiveClass.Status.LIVE, then=Value(0)),
            When(soon, then=Value(1)),
            default=Value(2),
        ),
        "scheduled_at",
        "id",
    )


def history(live_classes):
    """Over, with or without a recording. Latest first."""
    return live_classes.filter(
        status__in=[LiveClass.Status.ENDED, LiveClass.Status.CANCELLED]
    ).order_by("-scheduled_at", "-id")


# What a student can ask to see with ?show=
SHOWN = {"open": to_join_or_watch, "upcoming": upcoming, "history": history}


def student_live_access(
    live_class: LiveClass, enrollment: Enrollment, *, lessons: dict | None = None
) -> tuple[bool, str]:
    """Enforce the attendance rule: active course member AND lesson is not locked."""
    if live_class.course.status == Course.Status.DRAFT:
        return False, "This course is not available now."
    if enrollment.course_id != live_class.course_id or not enrollment.has_access:
        return False, "You do not have access to this course now."
    if not live_class.lesson.is_published or not live_class.lesson.subject.is_published:
        return False, "This lesson is not open now."
    if live_class.topic_id and not live_class.topic.is_published:
        return False, "This topic is not open now."
    if not has_subject_access(enrollment, live_class.lesson.subject_id):
        return False, "Payment is required to access this subject."
    if lessons is None:
        lessons = lessons_by_id(course_tree(live_class.course, enrollment))
    node = lessons.get(live_class.lesson.public_id)
    if node is None:
        return False, "This lesson is not open now."
    if node["state"] == "locked":
        locked_by = node.get("locked_by") or "previous lessons"
        return False, f"Complete {locked_by} first to unlock {node['title']}."
    return True, ""


def eligible_enrollments(live_class: LiveClass) -> list[Enrollment]:
    """Every active enrolled student for whom this live class's lesson is unlocked."""
    course = live_class.course
    lesson = live_class.lesson
    subject = lesson.subject
    if course.status == Course.Status.DRAFT or not (lesson.is_published and subject.is_published):
        return []
    if live_class.topic_id and not live_class.topic.is_published:
        return []

    enrollments = list(
        Enrollment.objects.all_tenants()
        .filter(
            academy_id=live_class.academy_id,
            course=course,
            status=Enrollment.Status.ACTIVE,
            student__status="active",
            student__user__is_active=True,
        )
        .select_related("student__user", "plan", "academy")
        .prefetch_related("subject_accesses__subject", "subject_accesses__plan")
    )
    candidates = [e for e in enrollments if e.has_access and has_subject_access(e, subject.pk)]
    if not candidates or not subject.is_sequential:
        return candidates

    lessons = list(
        Lesson.objects.all_tenants()
        .filter(subject=subject, is_published=True)
        .order_by("order", "id")
    )
    if not lessons or lessons[0].pk == lesson.pk:
        return [e for e in candidates if any(x.pk == lesson.pk for x in lessons)]

    target_idx = next((i for i, item in enumerate(lessons) if item.pk == lesson.pk), None)
    if target_idx is None:
        return []
    prior_lessons = lessons[:target_idx]
    relevant_ids = [x.pk for x in lessons[: target_idx + 1]]

    required_counts = dict(
        Material.objects.all_tenants()
        .filter(topic__lesson_id__in=[x.pk for x in prior_lessons], **REQUIRED)
        .values("topic__lesson_id")
        .annotate(n=Count("id"))
        .order_by()
        .values_list("topic__lesson_id", "n")
    )
    candidate_ids = [e.pk for e in candidates]
    done_counts: dict[tuple[int, int], int] = {
        (eid, lid): n
        for eid, lid, n in MaterialProgress.objects.all_tenants()
        .filter(
            enrollment_id__in=candidate_ids,
            completed_at__isnull=False,
            material__topic__lesson_id__in=[x.pk for x in prior_lessons],
            **{f"material__{k}": v for k, v in REQUIRED.items()},
        )
        .values("enrollment_id", "material__topic__lesson_id")
        .annotate(n=Count("id"))
        .order_by()
        .values_list("enrollment_id", "material__topic__lesson_id", "n")
    }
    unlocks: dict[int, set[int]] = defaultdict(set)
    for eid, lid in (
        LessonUnlock.objects.all_tenants()
        .filter(enrollment_id__in=candidate_ids, lesson_id__in=relevant_ids)
        .values_list("enrollment_id", "lesson_id")
    ):
        unlocks[eid].add(lid)

    eligible: list[Enrollment] = []
    for e in candidates:
        before_finished = True
        unlocked = unlocks[e.pk]
        locked = False
        for idx, item in enumerate(lessons[: target_idx + 1]):
            waiting = idx > 0 and not before_finished
            locked = waiting and item.pk not in unlocked
            if idx == target_idx:
                break
            total = required_counts.get(item.pk, 0)
            done = done_counts.get((e.pk, item.pk), 0)
            before_finished = (done == total) and not locked
        if not locked:
            eligible.append(e)
    return eligible
