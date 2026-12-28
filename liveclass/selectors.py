from collections import Counter

from django.db.models import (
    CharField,
    Count,
    F,
    FilteredRelation,
    IntegerField,
    Max,
    OuterRef,
    Q,
    Subquery,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce

from enrollments.models import Enrollment
from enrollments.selectors import accessible_subject_ids
from live.models import LiveAttendance, LiveClass
from live.selectors import eligible_enrollments
from liveclass.models import AttendanceSession, LiveClassEvent, LiveClassParticipant


def participants(live_class):
    """Everyone who was in the class, teachers too."""
    return LiveClassParticipant.objects.filter(live_class=live_class).select_related(
        "membership__user", "removed_by"
    )


def chat(live_class, before=None):
    """Chat messages, newest first. `before` is the id of a message already shown."""
    rows = (
        LiveClassEvent.objects.filter(live_class=live_class, type=LiveClassEvent.Type.CHAT)
        .select_related("participant__membership__user")
        .order_by("-occurred_at", "-id")
    )
    if before:
        seen = rows.filter(public_id=before).values_list("occurred_at", "pk").first()
        if seen is None:  # not saved yet: everything that is saved is older, or nearly
            return rows
        rows = rows.filter(Q(occurred_at__lt=seen[0]) | Q(occurred_at=seen[0], pk__lt=seen[1]))
    return rows


def recordings(live_class):
    return live_class.recordings.select_related("started_by", "material")


def removed_from(membership, live_classes) -> set[int]:
    """Which of these classes this person was put out of."""
    return set(
        LiveClassParticipant.objects.filter(
            membership=membership, live_class__in=live_classes, removed_at__isnull=False
        ).values_list("live_class_id", flat=True)
    )


# --- attendance reports --------------------------------------------------------------
def class_attendance(live_class):
    """A row for each student who was there, and for each who could have been: enrolments with
    `result`, `joined_at`, `left_at`, `seconds` and `stays`."""
    came = LiveAttendance.objects.filter(live_class=live_class)
    missing = []
    if live_class.status in (LiveClass.Status.LIVE, LiveClass.Status.ENDED):
        students = set(came.values_list("enrollment__student_id", flat=True))
        end = live_class.ended_at
        missing = [
            e.pk
            for e in eligible_enrollments(live_class)
            if e.student_id not in students and (end is None or e.starts_at <= end)
        ]
    stays = (
        AttendanceSession.objects.filter(
            participant__live_class=live_class, participant__membership=OuterRef("student")
        )
        .order_by()
        .values("participant")
        .annotate(n=Count("pk"))
        .values("n")
    )
    absent = "absent" if live_class.status == LiveClass.Status.ENDED else "not_joined"
    return (
        Enrollment.objects.select_related("student__user")
        .annotate(
            mine=FilteredRelation(
                "live_attendances", condition=Q(live_attendances__live_class=live_class)
            )
        )
        .filter(Q(mine__isnull=False) | Q(pk__in=missing))
        .annotate(
            result=Coalesce("mine__status", Value(absent), output_field=CharField()),
            joined_at=F("mine__joined_at"),
            left_at=F("mine__left_at"),
            seconds=Coalesce("mine__duration_seconds", 0),
            stays=Coalesce(Subquery(stays, output_field=IntegerField()), 0),
        )
    )


def stays(live_class, enrollment):
    return AttendanceSession.objects.filter(
        participant__live_class=live_class, participant__membership=enrollment.student_id
    )


def course_attendance(course):
    """Every active student of a course, over all of its classes that have ended."""
    ended = Q(live_attendances__live_class__status=LiveClass.Status.ENDED)
    return (
        Enrollment.objects.filter(course=course, status=Enrollment.Status.ACTIVE)
        .select_related("student__user", "plan", "academy")
        .prefetch_related("subject_accesses__subject", "subject_accesses__plan")
        .annotate(
            present=Count("live_attendances", filter=ended & Q(live_attendances__status="present")),
            left_early=Count(
                "live_attendances", filter=ended & Q(live_attendances__status="left_early")
            ),
            seconds=Coalesce(Sum("live_attendances__duration_seconds", filter=ended), 0),
            last_joined=Max("live_attendances__joined_at", filter=ended),
        )
    )


def classes_held(course, enrollments) -> dict[int, int]:
    """For each enrolment, how many classes ended since it began, in subjects it opens."""
    held = list(
        LiveClass.objects.filter(
            course=course,
            status=LiveClass.Status.ENDED,
            lesson__is_published=True,
            lesson__subject__is_published=True,
        )
        .exclude(topic__is_published=False)
        .order_by()
        .values_list("lesson__subject_id", "ended_at")
    )
    counts = Counter()
    for e in enrollments:
        allowed = accessible_subject_ids(e)
        counts[e.pk] = sum(
            at >= e.starts_at and (allowed is None or subject in allowed) for subject, at in held
        )
    return counts
