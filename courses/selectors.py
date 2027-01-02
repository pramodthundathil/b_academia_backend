from django.db.models import Count, Prefetch, Q

from courses.models import Course, CourseTrainer, Material, Subject, Topic
from rbac.models import Membership, Role


def is_trainer(membership: Membership) -> bool:
    # Data scope only (docs/04 section 7). What a trainer may do still comes from permissions.
    return membership.role.base_type == Role.BaseType.TRAINER


def courses_for(membership: Membership):
    """Courses this person may see: trainers see only the ones they teach."""
    courses = Course.objects.select_related("category", "image")
    if is_trainer(membership):
        courses = courses.filter(coursetrainer__trainer=membership)
    return courses


def with_trainers(path: str = "") -> Prefetch:
    """Who teaches, for each row of a list. `path` leads to the course: "exam__course__"."""
    trainers = CourseTrainer.objects.select_related("trainer__user").order_by("id")
    return Prefetch(f"{path}coursetrainer_set", queryset=trainers)


def trainer_names(course: Course | None) -> list[str]:
    """Needs `with_trainers` when used for a list."""
    if course is None:
        return []
    return [row.trainer.user.full_name for row in course.coursetrainer_set.all()]


def with_counts(courses):
    active = Q(enrollments__status="active")
    return courses.annotate(students=Count("enrollments", filter=active, distinct=True))


def curriculum(course: Course):
    """Everything in a course, as the people who build it see it."""
    ready, video = Q(materials__ready=True), Q(materials__kind=Material.Kind.RECORDING)
    topics = Topic.objects.annotate(
        recordings=Count("materials", filter=ready & video),
        references=Count("materials", filter=ready & ~video),
    ).order_by("order", "id")  # counting drops the usual order
    return Subject.objects.filter(course=course).prefetch_related(
        Prefetch("lessons__topics", queryset=topics)
    )


def materials(**where):
    """Files and links that have finished uploading."""
    return Material.objects.filter(ready=True, **where).select_related(
        "academy", "topic", "course", "uploaded_by", "related_video", "cover__academy"
    )


def published_materials(**where):
    """What students may see of them."""
    return materials(status=Material.Status.PUBLISHED, **where)


def topic_count(course: Course) -> int:
    return Topic.objects.filter(lesson__subject__course=course).count()
