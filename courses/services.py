from datetime import timedelta

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from common import audit
from common.exceptions import BusinessError
from courses import files
from courses.models import (
    Course,
    CourseImage,
    CourseTrainer,
    Lesson,
    Material,
    MaterialCover,
    Subject,
    Topic,
)
from courses.selectors import topic_count
from rbac.models import Membership, Role
from tenants.models import AcademySubscription
from tenants.services import check_limit

FIELDS = [
    "title", "description", "category", "level", "language", "access_months", "pass_percentage",
    "certificate_enabled",
]  # fmt: skip
MAX_ITEMS = 100  # per parent, so a curriculum can never become an endless list
PARENT = {Subject: "course", Lesson: "subject", Topic: "lesson"}


def parent_field(model) -> str:
    return PARENT.get(model) or model.PARENT


@transaction.atomic
def create_course(academy, *, actor, **data) -> Course:
    course = Course.objects.create(academy=academy, created_by=actor, **data)
    after = audit.snapshot(course, FIELDS)
    audit.record("course.created", course, actor=actor, academy=academy, after=after)
    return course


@transaction.atomic
def update_course(course: Course, *, actor, **data) -> Course:
    before = audit.snapshot(course, FIELDS)
    for key, value in data.items():
        setattr(course, key, value)
    course.save()
    audit.record(
        "course.updated",
        course,
        actor=actor,
        academy=course.academy,
        before=before,
        after=audit.snapshot(course, FIELDS),
    )
    return course


def set_image(course: Course, upload, *, actor) -> None:
    name, data = files.course_image(upload)  # before the lock, because it takes a moment
    with transaction.atomic():
        AcademySubscription.objects.select_for_update().get(academy=course.academy)
        check_limit(course.academy, "storage", adding=len(data) / files.GB)
        _clear_image(course)
        image = CourseImage.objects.create(
            academy=course.academy, course=course, file_name=name, size=len(data)
        )
        _record_image(course, actor, name)
        files.write_at(files.path_of(image), 0, data)


@transaction.atomic
def remove_image(course: Course, *, actor) -> None:
    if _clear_image(course):
        _record_image(course, actor, "")


def _clear_image(course: Course) -> bool:
    image = CourseImage.objects.filter(course=course).select_related("academy").first()
    if image:
        image.delete()  # its file goes too
    return image is not None


def _record_image(course: Course, actor, name: str) -> None:
    audit.record(
        "course.image_changed", course, actor=actor, academy=course.academy, after={"image": name}
    )


@transaction.atomic
def delete_course(course: Course, *, actor) -> None:
    from api.views.exams import marks_of
    from enrollments.models import Enrollment
    from progress.selectors import percent, required_counts, with_progress

    # Snapshot course/plan names and scorecard on enrollments so students & academy retain history
    enrollments = list(
        with_progress(Enrollment.objects.filter(course=course).select_related("plan"))
    )
    totals = required_counts([course.id])
    total = totals.get(course.id, 0)
    for enrollment in enrollments:
        enrollment.course_title = enrollment.course_title or course.title
        if enrollment.plan and not enrollment.plan_name:
            enrollment.plan_name = enrollment.plan.name
        enrollment.scorecard_snapshot = {
            **marks_of(enrollment),
            "done": enrollment.done,
            "total": total,
            "percent": percent(enrollment.done, total),
        }
        enrollment.course = None
        enrollment.plan = None
        enrollment.save(
            update_fields=[
                "course_title",
                "plan_name",
                "scorecard_snapshot",
                "course",
                "plan",
                "updated_at",
            ]
        )

    audit.record("course.deleted", course, actor=actor, academy=course.academy)
    course.delete()


def missing_to_publish(course: Course) -> list[str]:
    from enrollments.models import StudentPlan

    missing = []
    if not topic_count(course):
        missing.append("a lesson with at least one topic")
    if not CourseTrainer.objects.filter(course=course).exists():
        missing.append("a trainer")
    if not StudentPlan.objects.filter(course=course, is_active=True).exists():
        missing.append("a fee plan")
    return missing


@transaction.atomic
def set_course_status(course: Course, status: str, *, actor) -> Course:
    if status == Course.Status.PUBLISHED:
        missing = missing_to_publish(course)
        if missing:
            raise BusinessError(f"Before publishing, add {', '.join(missing)}.")
    before = {"status": course.status}
    course.status = status
    course.save()
    audit.record(
        f"course.{status}",
        course,
        actor=actor,
        academy=course.academy,
        before=before,
        after={"status": status},
    )
    return course


@transaction.atomic
def set_trainers(course: Course, trainers: list[Membership], *, actor) -> None:
    if any(t.role.base_type != Role.BaseType.TRAINER for t in trainers):
        raise BusinessError("Only trainers can be assigned to a course.")
    before = sorted(str(t.user) for t in course_trainers(course))
    CourseTrainer.objects.filter(course=course).exclude(trainer__in=trainers).delete()
    for trainer in trainers:
        CourseTrainer.objects.get_or_create(
            academy_id=course.academy_id, course=course, trainer=trainer
        )
    audit.record(
        "course.trainers_changed",
        course,
        actor=actor,
        academy=course.academy,
        before={"trainers": before},
        after={"trainers": sorted(str(t.user) for t in trainers)},
    )


def course_trainers(course: Course):
    return Membership.objects.filter(coursetrainer__course=course).select_related("user", "role")


@transaction.atomic
def add_item(model, parent, **data):
    """Add a subject, lesson, topic or exam question at the end of its parent."""
    field = parent_field(model)
    type(parent).objects.select_for_update().get(pk=parent.pk)
    siblings = model.objects.filter(**{field: parent})
    if siblings.count() >= MAX_ITEMS:
        raise BusinessError(f"You can add up to {MAX_ITEMS} here.")
    last = siblings.aggregate(m=Max("order"))["m"]
    order = 0 if last is None else last + 1
    return model.objects.create(
        academy_id=parent.academy_id, order=order, **{field: parent}, **data
    )


@transaction.atomic
def move_item(item, step: int) -> None:
    """Move a subject, lesson, topic or exam question one place up (-1) or down (1)."""
    field = parent_field(type(item))
    siblings = list(
        type(item)
        .objects.select_for_update()
        .filter(**{f"{field}_id": getattr(item, f"{field}_id")})
    )
    here = siblings.index(item)
    there = here + step
    if not 0 <= there < len(siblings):
        return
    siblings[here], siblings[there] = siblings[there], siblings[here]
    for order, sibling in enumerate(siblings):
        sibling.order = order
    type(item).objects.bulk_update(siblings, ["order"])


# --- materials -----------------------------------------------------------------
@transaction.atomic
def add_material(
    course: Course, *, actor, kind: str, title: str, topic: Topic | None = None, url: str = "",
    file_name: str = "", size: int = 0, duration_seconds: int = 0, is_required: bool | None = None,
    description: str = "", status: str = Material.Status.PUBLISHED,
) -> Material:  # fmt: skip
    """Add a link, or open an upload that `add_chunk` then fills."""
    if topic and topic.lesson.subject.course_id != course.pk:
        raise BusinessError("This topic is not in the course.")
    # Lock the subscription so simultaneous uploads cannot pass the storage limit together.
    AcademySubscription.objects.select_for_update().get(academy=course.academy)
    if Material.objects.filter(course=course, topic=topic).count() >= MAX_ITEMS:
        raise BusinessError(f"You can add up to {MAX_ITEMS} here.")
    is_link = kind == Material.Kind.LINK
    if not is_link:
        _check_file(course.academy, kind, file_name, size)
    _check_status(kind, status)
    material = Material.objects.create(
        academy=course.academy,
        course=course,
        topic=topic,
        kind=kind,
        title=title or file_name,
        description=description,
        status=status,
        url=url if is_link else "",
        file_name="" if is_link else file_name,
        size=0 if is_link else size,
        ready=is_link,
        is_required=(kind == Material.Kind.RECORDING) if is_required is None else is_required,
        duration_seconds=duration_seconds,
        uploaded_by=actor,
    )
    if is_link:
        _record_added(material, actor)
    return material


def _check_file(academy, kind: str, file_name: str, size: int) -> None:
    if not files.is_allowed(kind, file_name):
        raise BusinessError(f"{file_name}: this type of file cannot be uploaded here.")
    most = files.MAX_SIZE[kind]
    if size > most:
        raise BusinessError(f"{file_name} is too large. The most is {most // 1024**2} MB.")
    check_limit(academy, "storage", adding=size / files.GB)


def _check_status(kind: str, status: str) -> None:
    if kind == Material.Kind.RECORDING and status != Material.Status.PUBLISHED:
        raise BusinessError("A recording cannot be a draft or archived. Delete it instead.")


@transaction.atomic
def replace_file(material: Material, *, actor, file_name: str, size: int) -> Material:
    """Open an upload that takes the place of a PDF. Students keep the old one until it is done."""
    if files.viewer(material.file_name) != "pdf" or files.viewer(file_name) != "pdf":
        raise BusinessError("Only a PDF can be replaced, and only with another PDF.")
    AcademySubscription.objects.select_for_update().get(academy=material.academy)
    _check_file(material.academy, material.kind, file_name, size)
    return Material.objects.create(
        academy=material.academy,
        course_id=material.course_id,
        kind=material.kind,
        title=material.title,
        file_name=file_name,
        size=size,
        uploaded_by=actor,
        replaces=material,
    )


def _finish_replacing(new: Material, actor) -> Material:
    """The book keeps its name, its place in the course and everyone's progress."""
    book = (
        Material.objects.select_for_update(of=("self",))
        .select_related("academy", "course")
        .get(pk=new.replaces_id)
    )
    fields = ["file_name", "size", "page_count"]
    before = audit.snapshot(book, fields)
    for name in [*fields, "received"]:
        setattr(book, name, getattr(new, name))
    book.save(update_fields=[*fields, "received", "updated_at"])
    audit.record(
        "material.replaced", book, actor=actor, academy=book.academy, before=before,
        after=audit.snapshot(book, fields),
    )  # fmt: skip
    source, target = files.path_of(new), files.path_of(book)
    new.delete()
    source.replace(target)  # last, so a problem above leaves the old file as it was
    return book


@transaction.atomic
def set_cover(material: Material, upload) -> Material:
    if files.viewer(material.file_name) != "pdf":
        raise BusinessError("Only a PDF can have a cover.")
    name, data = files.read_image(upload)
    AcademySubscription.objects.select_for_update().get(academy=material.academy)
    check_limit(material.academy, "storage", adding=len(data) / files.GB)
    remove_cover(material)
    cover = MaterialCover.objects.create(
        academy=material.academy, material=material, file_name=name, size=len(data)
    )
    files.write_at(files.path_of(cover), 0, data)
    return material


def remove_cover(material: Material) -> None:
    # One at a time, so that its file is removed too.
    for cover in MaterialCover.objects.filter(material=material).select_related("academy"):
        cover.delete()


def _record_added(material: Material, actor) -> None:
    audit.record(
        "material.added",
        material,
        actor=actor,
        academy=material.academy,
        after={"kind": material.kind, "course": material.course.title},
    )


@transaction.atomic
def add_chunk(material: Material, offset: int, data: bytes, *, actor) -> Material:
    """Save the next piece of a file. A piece sent twice, or out of turn, changes nothing:
    the caller carries on from `received`."""
    m = (
        Material.objects.select_for_update(of=("self",))
        .select_related("academy", "course")
        .get(pk=material.pk)
    )
    if m.ready or offset != m.received:
        return m
    if not data or len(data) > min(files.CHUNK, m.size - m.received):
        raise BusinessError("The upload does not match the file. Please try again.")
    if offset == 0 and not files.looks_right(m.file_name, data):
        raise BusinessError(f"{m.file_name} is damaged, or is not that type of file.")
    files.write_at(files.path_of(m), offset, data)
    m.received += len(data)
    m.ready = m.received == m.size
    if m.ready and files.viewer(m.file_name) == "pdf":
        m.page_count = files.pdf_pages(files.path_of(m), m.file_name)
        m.size = m.received = files.gather_index(files.path_of(m), m.page_count)
    if m.ready and m.replaces_id:
        return _finish_replacing(m, actor)
    m.save(update_fields=["size", "received", "ready", "page_count", "updated_at"])
    if m.ready:
        _record_added(m, actor)
    return m


def update_material(material: Material, **data) -> Material:
    video = data.get("related_video")
    if video and not (
        video.kind == Material.Kind.RECORDING
        and video.topic_id == material.topic_id
        and video.pk != material.pk
    ):
        raise BusinessError("Choose a recording from the same topic.")
    _check_status(material.kind, data.get("status", material.status))
    for key, value in data.items():
        setattr(material, key, value)
    material.save(update_fields=[*data, "updated_at"])
    return material


@transaction.atomic
def delete_material(material: Material, *, actor) -> None:
    if material.ready:
        audit.record("material.deleted", material, actor=actor, academy=material.academy)
    material.delete()


def clear_unfinished_uploads() -> int:
    """Daily job: remove uploads abandoned for a day, which also frees their storage."""
    old = Material.objects.all_tenants().filter(
        ready=False, updated_at__lt=timezone.now() - timedelta(days=1)
    )
    return old.select_related("academy").delete()[0]
