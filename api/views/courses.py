from django.db import transaction
from django.db.models import Q
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from api.serializers import (
    CategorySerializer,
    CourseRow,
    CourseSerializer,
    LessonRowSerializer,
    LessonSerializer,
    MaterialSerializer,
    MemberSerializer,
    StudentPlanSerializer,
    SubjectRowSerializer,
    SubjectSerializer,
    TenantField,
    TopicRowSerializer,
    TopicSerializer,
)
from api.views.base import TenantViewSet
from common import audit
from common.exceptions import BusinessError
from courses import selectors, services
from courses.models import Category, Course, Lesson, Subject, Topic
from enrollments.models import Enrollment, StudentPlan
from progress.selectors import has_progress
from rbac.models import Membership


class CategoryViewSet(TenantViewSet):
    required = {"list": "course.view", "create": "course.create", "destroy": "course.update"}
    search = ["name"]
    filters = {"id": "public_id"}

    def get_queryset(self):
        return Category.objects.all()

    def list(self, request):
        return self.paginated(self.filter_queryset(self.get_queryset()), CategorySerializer)

    def create(self, request):
        s = CategorySerializer(data=request.data)
        s.is_valid(raise_exception=True)
        s.save(academy=request.academy)
        return Response(s.data, status=201)

    def destroy(self, request, public_id):
        self.get_object().delete()
        return Response(status=204)


def topic_detail(topic: Topic, membership, find=selectors.materials) -> dict:
    """A topic with everything there is to watch and read in it."""
    items = find(topic=topic)[: services.MAX_ITEMS]
    context = {"membership": membership}
    return {
        **TopicSerializer(topic).data,
        "materials": MaterialSerializer(items, many=True, context=context).data,
    }


class TrainersInput(serializers.Serializer):
    trainers = TenantField(Membership, many=True)


class ImageInput(serializers.Serializer):
    file = serializers.FileField()


class CourseViewSet(TenantViewSet):
    required = {
        "list": "course.view",
        "retrieve": "course.view",
        "curriculum": "course.view",
        "create": "course.create",
        "partial_update": "course.update",
        "destroy": "course.delete",
        "publish": "course.publish",
        "unpublish": "course.publish",
        "archive": "course.publish",
        "trainers": "course.assign_trainer",
        "image": "course.update",
    }
    search = ["title", "category__name"]
    filters = {"status": "status", "id": "public_id"}
    sortable = {"title": "title", "added": "created_at"}

    def get_queryset(self):
        return selectors.with_counts(selectors.courses_for(self.request.membership))

    def list(self, request):
        courses = self.get_queryset().prefetch_related(selectors.with_trainers())
        return self.paginated(self.filter_queryset(courses), CourseRow)

    def _out(self, course) -> dict:
        return CourseSerializer(course, context={"membership": self.request.membership}).data

    def _detail(self, course) -> dict:
        trainers = services.course_trainers(course)
        return {
            **self._out(course),
            "trainers": MemberSerializer(trainers, many=True).data,
            "missing_to_publish": services.missing_to_publish(course),
        }

    def retrieve(self, request, public_id):
        return Response(self._detail(self.get_object()))

    def create(self, request):
        data = self.valid(CourseSerializer)
        course = services.create_course(request.academy, actor=request.user, **data)
        return Response(self._out(course), status=201)

    def partial_update(self, request, public_id):
        course = self.get_object()
        data = self.valid(CourseSerializer, instance=course, partial=True)
        services.update_course(course, actor=request.user, **data)
        return Response(self._detail(course))

    def destroy(self, request, public_id):
        services.delete_course(self.get_object(), actor=request.user)
        return Response(status=204)

    def _set_status(self, request, status) -> Response:
        course = services.set_course_status(self.get_object(), status, actor=request.user)
        return Response(self._detail(course))

    @action(detail=True, methods=["post"])
    def publish(self, request, public_id):
        return self._set_status(request, Course.Status.PUBLISHED)

    @action(detail=True, methods=["post"])
    def unpublish(self, request, public_id):
        return self._set_status(request, Course.Status.DRAFT)

    @action(detail=True, methods=["post"])
    def archive(self, request, public_id):
        return self._set_status(request, Course.Status.ARCHIVED)

    @action(detail=True, methods=["put"])
    def trainers(self, request, public_id):
        course = self.get_object()
        services.set_trainers(course, self.valid(TrainersInput)["trainers"], actor=request.user)
        return Response(self._detail(course))

    @action(detail=True, methods=["put", "delete"], parser_classes=[MultiPartParser])
    def image(self, request, public_id):
        course = self.get_object()
        if request.method == "DELETE":
            services.remove_image(course, actor=request.user)
        else:
            services.set_image(course, self.valid(ImageInput)["file"], actor=request.user)
        return Response(self._detail(self.get_object()))

    @action(detail=True, methods=["get"])
    def curriculum(self, request, public_id):
        tree = selectors.curriculum(self.get_object())
        return Response(SubjectSerializer(tree, many=True).data)


def check_teaches(request, course: Course) -> None:
    if not selectors.courses_for(request.membership).filter(pk=course.pk).exists():
        raise BusinessError("You do not teach this course.")


class CurriculumViewSet(TenantViewSet):
    """Subjects, lessons and topics share the same simple rules."""

    model = serializer = row = None
    path = ""  # from the model to its course
    parents: list[str] = []  # what a row in the list names, nearest first
    listed: list[str] = []  # the order of the list

    @property
    def search(self) -> list[str]:
        """Its own name, and its parent's unless every row in the list has the same parent."""
        parent = services.PARENT[self.model]
        return ["title"] if self.request.query_params.get(parent) else ["title", f"{parent}__title"]

    def list(self, request):
        """To choose from. The whole tree of one course is `curriculum`."""
        found = self.filter_queryset(self.get_queryset()).select_related(*self.parents)
        return self.paginated(found.order_by(*self.listed), self.row)

    def get_queryset(self):
        mine = selectors.courses_for(self.request.membership)
        return self.model.objects.filter(**{f"{self.path}__in": mine})

    def create(self, request):
        data = self.valid(self.serializer)
        parent = data.pop(services.PARENT[self.model])
        self._check_scope(parent)
        with transaction.atomic():
            item = services.add_item(self.model, parent, **data)
            self._record("created", item, after={"in": str(parent)})
        return Response(self.serializer(item).data, status=201)

    def _record(self, what: str, item, **details) -> None:
        name = f"{self.model._meta.model_name}.{what}"
        request = self.request
        audit.record(name, item, actor=request.user, academy=request.academy, **details)

    def _check_scope(self, parent) -> None:
        course = parent
        for step in ("lesson", "subject", "course"):
            course = getattr(course, step, course)
        check_teaches(self.request, course)

    def partial_update(self, request, public_id):
        item = self.get_object()
        s = self.serializer(item, data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        s.validated_data.pop(services.PARENT[self.model], None)  # items stay in place
        before = audit.snapshot(item, list(s.validated_data))
        with transaction.atomic():
            s.save()
            name = f"{self.model._meta.model_name}.updated"
            audit.record_update(name, item, before, actor=request.user, academy=request.academy)
        return Response(s.data)

    def destroy(self, request, public_id):
        item = self.get_object()
        if has_progress(item):
            raise BusinessError("Students have already started this. Hide it instead.")
        with transaction.atomic():
            self._record("deleted", item)
            item.delete()
        return Response(status=204)

    @action(detail=True, methods=["post"])
    def move(self, request, public_id):
        step = {"up": -1, "down": 1}.get(request.data.get("direction"))
        if step is None:
            raise serializers.ValidationError({"direction": ["Use up or down."]})
        item = self.get_object()
        with transaction.atomic():
            services.move_item(item, step)
            self._record("moved", item)
        return Response(status=204)


def _rules(name: str) -> dict[str, str]:
    return {
        "list": "course.view",
        "create": f"{name}.create",
        "partial_update": f"{name}.update",
        "move": f"{name}.update",
        "destroy": f"{name}.delete",
    }


class SubjectViewSet(CurriculumViewSet):
    model, serializer, path = Subject, SubjectSerializer, "course"
    required = _rules("subject")
    row, parents = SubjectRowSerializer, ["course"]
    listed = ["course__title", "course_id", "order", "id"]
    filters = {"course": "course__public_id", "id": "public_id"}


class LessonViewSet(CurriculumViewSet):
    model, serializer, path = Lesson, LessonSerializer, "subject__course"
    required = _rules("lesson")
    row, parents = LessonRowSerializer, ["subject"]
    listed = ["subject__order", "subject_id", "order", "id"]
    filters = {
        "course": "subject__course__public_id",
        "subject": "subject__public_id",
        "id": "public_id",
    }


class TopicViewSet(CurriculumViewSet):
    model, serializer, path = Topic, TopicSerializer, "lesson__subject__course"
    row, parents = TopicRowSerializer, ["lesson__subject"]
    listed = [
        "lesson__subject__order", "lesson__subject_id", "lesson__order", "lesson_id", "order", "id",
    ]  # fmt: skip
    filters = {
        "course": "lesson__subject__course__public_id",
        "lesson": "lesson__public_id",
        "id": "public_id",
    }
    required = {**_rules("topic"), "retrieve": "course.view"}

    def retrieve(self, request, public_id):
        return Response(topic_detail(self.get_object(), request.membership))


class StudentPlanViewSet(TenantViewSet):
    required = {
        "list": "course.view",
        "create": "plan.manage",
        "partial_update": "plan.manage",
        "destroy": "plan.manage",
    }
    search = ["name", "subject__title"]
    filters = {
        "id": "public_id",
        "course": "course__public_id",
        "subject": "subject__public_id",
        "active": "is_active",
    }

    def get_queryset(self):
        mine = selectors.courses_for(self.request.membership)
        plans = StudentPlan.objects.filter(course__in=mine).select_related("course", "subject")
        # What a student of this subject can pay: its own plans, and those of the whole course.
        if subject := self.request.query_params.get("covers"):
            plans = plans.filter(Q(subject=None) | Q(subject__public_id=subject))
        return plans

    def list(self, request):
        return self.paginated(self.filter_queryset(self.get_queryset()), StudentPlanSerializer)

    def create(self, request):
        s = StudentPlanSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        s.save(academy=request.academy)
        return Response(s.data, status=201)

    def partial_update(self, request, public_id):
        s = StudentPlanSerializer(self.get_object(), data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        s.save()
        return Response(s.data)

    def destroy(self, request, public_id):
        plan = self.get_object()
        if Enrollment.objects.filter(plan=plan).exists():
            raise BusinessError("Students are on this plan. Turn it off instead.")
        plan.delete()
        return Response(status=204)
