from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.response import Response

from api.serializers import (
    CategorySerializer,
    CourseSerializer,
    LessonSerializer,
    MaterialSerializer,
    MemberSerializer,
    StudentPlanSerializer,
    SubjectSerializer,
    TenantField,
    TopicSerializer,
)
from api.views.base import TenantViewSet
from common.exceptions import BusinessError
from courses import selectors, services
from courses.models import Category, Course, Lesson, Subject, Topic
from enrollments.models import Enrollment, StudentPlan
from progress.selectors import has_progress
from rbac.models import Membership


class CategoryViewSet(TenantViewSet):
    required = {"list": "course.view", "create": "course.create", "destroy": "course.update"}

    def get_queryset(self):
        return Category.objects.all()

    def list(self, request):
        return self.paginated(self.get_queryset(), CategorySerializer)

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
    }
    search = ["title", "category__name"]
    filters = {"status": "status"}
    sortable = {"title": "title", "added": "created_at"}

    def get_queryset(self):
        return selectors.with_counts(selectors.courses_for(self.request.membership))

    def list(self, request):
        return self.paginated(self.filter_queryset(self.get_queryset()), CourseSerializer)

    def _detail(self, course) -> dict:
        trainers = services.course_trainers(course)
        return {
            **CourseSerializer(course).data,
            "trainers": MemberSerializer(trainers, many=True).data,
            "missing_to_publish": services.missing_to_publish(course),
        }

    def retrieve(self, request, public_id):
        return Response(self._detail(self.get_object()))

    def create(self, request):
        data = self.valid(CourseSerializer)
        course = services.create_course(request.academy, actor=request.user, **data)
        return Response(CourseSerializer(course).data, status=201)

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

    @action(detail=True, methods=["get"])
    def curriculum(self, request, public_id):
        tree = selectors.curriculum(self.get_object())
        return Response(SubjectSerializer(tree, many=True).data)


def check_teaches(request, course: Course) -> None:
    if not selectors.courses_for(request.membership).filter(pk=course.pk).exists():
        raise BusinessError("You do not teach this course.")


class CurriculumViewSet(TenantViewSet):
    """Subjects, lessons and topics share the same simple rules."""

    model = serializer = None
    path = ""  # from the model to its course

    def get_queryset(self):
        mine = selectors.courses_for(self.request.membership)
        return self.model.objects.filter(**{f"{self.path}__in": mine})

    def create(self, request):
        data = self.valid(self.serializer)
        parent = data.pop(services.PARENT[self.model])
        self._check_scope(parent)
        item = services.add_item(self.model, parent, **data)
        return Response(self.serializer(item).data, status=201)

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
        s.save()
        return Response(s.data)

    def destroy(self, request, public_id):
        item = self.get_object()
        if has_progress(item):
            raise BusinessError("Students have already started this. Hide it instead.")
        item.delete()
        return Response(status=204)

    @action(detail=True, methods=["post"])
    def move(self, request, public_id):
        step = {"up": -1, "down": 1}.get(request.data.get("direction"))
        if step is None:
            raise serializers.ValidationError({"direction": ["Use up or down."]})
        services.move_item(self.get_object(), step)
        return Response(status=204)


def _rules(name: str) -> dict[str, str]:
    return {
        "create": f"{name}.create",
        "partial_update": f"{name}.update",
        "move": f"{name}.update",
        "destroy": f"{name}.delete",
    }


class SubjectViewSet(CurriculumViewSet):
    model, serializer, path = Subject, SubjectSerializer, "course"
    required = _rules("subject")


class LessonViewSet(CurriculumViewSet):
    model, serializer, path = Lesson, LessonSerializer, "subject__course"
    required = _rules("lesson")


class TopicViewSet(CurriculumViewSet):
    model, serializer, path = Topic, TopicSerializer, "lesson__subject__course"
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
    filters = {
        "course": "course__public_id",
        "subject": "subject__public_id",
        "active": "is_active",
    }

    def get_queryset(self):
        mine = selectors.courses_for(self.request.membership)
        return StudentPlan.objects.filter(course__in=mine).select_related("course", "subject")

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
