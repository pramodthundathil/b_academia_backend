from django.db import transaction
from django.utils import timezone

from common import audit
from common.exceptions import BusinessError
from courses.models import Lesson, Material
from enrollments.models import Enrollment
from progress.models import LessonUnlock, MaterialProgress

WATCHED = 90  # percent of a recording that counts as watching it
FASTEST = 2  # playback speed
SPARE = 5  # seconds allowed for a slow network
LONGEST_GAP = 600  # seconds one report may cover
MAX_READING_REPORT = 60  # cap one foreground-reading report


def merge(ranges: list[list[float]]) -> list[list[float]]:
    """Join parts that overlap or touch, so watching twice never counts twice."""
    out: list[list[float]] = []
    for start, end in sorted(ranges):
        if out and start <= out[-1][1] + 1:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return out


def mark_opened(enrollment: Enrollment, material: Material) -> MaterialProgress:
    """Opening a file or link finishes it. A recording has to be watched."""
    now = timezone.now()
    finished = {} if material.kind == Material.Kind.RECORDING else {"completed_at": now}
    row, new = MaterialProgress.objects.get_or_create(
        enrollment=enrollment,
        material=material,
        defaults={"academy_id": enrollment.academy_id, **finished},
    )
    if not new:
        row.last_seen_at = now
        row.completed_at = row.completed_at or finished.get("completed_at")
        row.save(update_fields=["last_seen_at", "completed_at", "updated_at"])
    return row


@transaction.atomic
def record_reading(
    enrollment: Enrollment,
    material: Material,
    *,
    seconds: int,
    bookmarked: bool | None = None,
    complete: bool = False,
    page: int | None = None,
) -> MaterialProgress:
    if material.kind == Material.Kind.RECORDING:
        raise BusinessError("This is a recording.")
    if seconds > MAX_READING_REPORT:
        raise BusinessError("Reading reports may cover at most one minute.")

    MaterialProgress.objects.get_or_create(
        enrollment=enrollment, material=material, defaults={"academy_id": enrollment.academy_id}
    )
    row = MaterialProgress.objects.select_for_update().get(enrollment=enrollment, material=material)
    row.reading_seconds += seconds
    row.last_seen_at = timezone.now()
    if bookmarked is not None:
        row.bookmarked = bookmarked
    if complete and row.completed_at is None:
        row.completed_at = row.last_seen_at
    if page is not None:
        pages = material.page_count
        row.position = min(page, pages) if pages else page
        if pages:
            row.percent = max(row.percent, min(100, page * 100 // pages))
    row.save(
        update_fields=[
            "position",
            "percent",
            "reading_seconds",
            "last_seen_at",
            "bookmarked",
            "completed_at",
            "updated_at",
        ]
    )
    return row


@transaction.atomic
def record_watched(
    enrollment: Enrollment, material: Material, *, ranges, position: float, duration: float
) -> MaterialProgress:
    if material.kind != Material.Kind.RECORDING:
        raise BusinessError("This is not a recording.")
    MaterialProgress.objects.get_or_create(
        enrollment=enrollment, material=material, defaults={"academy_id": enrollment.academy_id}
    )
    row = MaterialProgress.objects.select_for_update().get(enrollment=enrollment, material=material)
    now = timezone.now()
    length = material.duration_seconds or duration
    ranges = [[a, min(b, length)] for a, b in ranges if a < min(b, length)]
    claimed = sum(b - a for a, b in ranges)
    passed = (now - row.last_seen_at).total_seconds()
    if claimed > min(passed, LONGEST_GAP) * FASTEST + SPARE:
        row.flagged = True  # nobody can watch that much in that time, so none of it counts
    elif ranges:
        row.ranges = merge([*row.ranges, *ranges])
        row.watched_seconds += claimed
        seen = sum(b - a for a, b in row.ranges)
        row.percent = min(100, int(seen * 100 / length))
        if row.percent >= WATCHED and row.completed_at is None:
            row.completed_at = now
    # Not cut to `length`: a length typed in wrongly must not lose the student's place.
    row.position = min(position, duration)
    row.last_seen_at = now
    row.save()
    return row


@transaction.atomic
def unlock_lesson(lesson: Lesson, enrollment: Enrollment, *, reason: str, actor) -> LessonUnlock:
    if lesson.subject.course_id != enrollment.course_id:
        raise BusinessError("This student is not in that course.")
    unlock, new = LessonUnlock.objects.get_or_create(
        enrollment=enrollment,
        lesson=lesson,
        defaults={"academy_id": enrollment.academy_id, "reason": reason, "by_user": actor},
    )
    if new:
        audit.record(
            "lesson.unlocked",
            lesson,
            actor=actor,
            academy=enrollment.academy,
            after={"student": str(enrollment)},
            reason=reason,
        )
    return unlock
