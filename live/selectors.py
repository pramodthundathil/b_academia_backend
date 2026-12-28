import base64
import hashlib
import hmac
import json
import time
from collections import defaultdict

from django.conf import settings
from django.db.models import Count

from courses.models import Course, Lesson, Material
from courses.selectors import courses_for
from enrollments.models import Enrollment
from enrollments.selectors import accessible_subject_ids, has_subject_access
from live.models import LiveAttendance, LiveClass
from progress.models import LessonUnlock, MaterialProgress
from progress.selectors import REQUIRED, course_tree, lessons_by_id


def live_classes_for(membership):
    """Live classes in courses this trainer/staff member may view."""
    return (
        LiveClass.objects.filter(course__in=courses_for(membership))
        .select_related(
            "academy",
            "course",
            "lesson__subject",
            "topic",
            "host",
            "created_by",
            "recording",
        )
        .annotate(attended_count=Count("attendances", distinct=True))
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


def attendance_report(live_class: LiveClass) -> list[dict]:
    """Attendance rows for a live class: attendees plus absent eligible students."""
    rows = list(
        LiveAttendance.objects.filter(live_class=live_class)
        .select_related("enrollment__student__user")
        .order_by("-joined_at", "enrollment__student__user__full_name")
    )
    by_enrollment = {r.enrollment_id: r for r in rows}
    report = [
        {
            "id": str(r.public_id),
            "enrollment_id": str(r.enrollment.public_id),
            "student_id": str(r.enrollment.student.public_id),
            "student": r.enrollment.student.user.full_name,
            "student_email": r.enrollment.student.user.email,
            "status": r.status,
            "joined_at": r.joined_at,
            "left_at": r.left_at,
            "duration_seconds": r.duration_seconds,
        }
        for r in rows
    ]
    if live_class.status in (LiveClass.Status.LIVE, LiveClass.Status.ENDED):
        absent_status = "absent" if live_class.status == LiveClass.Status.ENDED else "not_joined"
        for e in eligible_enrollments(live_class):
            if e.pk in by_enrollment:
                continue
            report.append(
                {
                    "id": "",
                    "enrollment_id": str(e.public_id),
                    "student_id": str(e.student.public_id),
                    "student": e.student.user.full_name,
                    "student_email": e.student.user.email,
                    "status": absent_status,
                    "joined_at": None,
                    "left_at": None,
                    "duration_seconds": 0,
                }
            )
    return report


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _jitsi_jwt(live_class: LiveClass, user, *, is_moderator: bool) -> str:
    app_id = getattr(settings, "JITSI_APP_ID", "")
    secret = getattr(settings, "JITSI_APP_SECRET", "")
    if not (app_id and secret):
        return ""
    domain = live_class.jitsi_domain or settings.JITSI_DOMAIN
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "aud": "jitsi",
        "iss": app_id,
        "sub": domain,
        "room": live_class.room_name,
        "iat": now,
        "nbf": now - 10,
        "exp": now + 6 * 3600,
        "context": {
            "user": {
                "id": str(user.public_id),
                "name": user.full_name,
                "email": user.email,
                "moderator": is_moderator,
            }
        },
    }
    signing_input = (
        f"{_b64url(json.dumps(header, separators=(',', ':')).encode())}."
        f"{_b64url(json.dumps(payload, separators=(',', ':')).encode())}"
    )
    sig = hmac.new(secret.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64url(sig)}"


def jitsi_config(live_class: LiveClass, user, *, is_moderator: bool) -> dict | None:
    if live_class.engine != LiveClass.Engine.JITSI:
        return None
    domain = live_class.jitsi_domain or settings.JITSI_DOMAIN
    return {
        "domain": domain,
        "room_name": live_class.room_name,
        "meeting_url": live_class.meeting_url or f"https://{domain}/{live_class.room_name}",
        "jwt": _jitsi_jwt(live_class, user, is_moderator=is_moderator),
        "display_name": user.full_name,
        "email": user.email,
        "is_moderator": is_moderator,
    }
