from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from api.live_serializers import (
    LiveClassEdit,
    LiveClassInput,
    LiveClassSerializer,
    LiveRecordingInput,
    MyLiveClassSerializer,
)
from api.pagination import DefaultPagination
from api.permissions import ANY_MEMBER
from api.serializers import MaterialSerializer
from api.views.base import TenantViewSet
from api.views.courses import check_teaches
from api.views.learn import open_course
from common.exceptions import BusinessError
from courses import files
from enrollments.models import Enrollment
from enrollments.selectors import accessible_subject_ids
from live import native, selectors, services
from live.models import LiveAttendance, LiveClass
from live.tasks import live_class_url
from progress.selectors import course_tree, lessons_by_id


class LiveClassViewSet(TenantViewSet):
    required = {
        "list": "live.view",
        "retrieve": "live.view",
        "create": "live.schedule",
        "partial_update": "live.update",
        "destroy": "live.cancel",
        "start": "live.host",
        "end": "live.host",
        "cancel": "live.cancel",
        "join": "live.host",
        "attendance": "live.attendance_view",
        "recording": "live.host",
    }
    search = ["title", "lesson__title", "topic__title", "course__title"]
    filters = {
        "course": "course__public_id",
        "lesson": "lesson__public_id",
        "topic": "topic__public_id",
        "status": "status",
    }
    sortable = {"scheduled": "scheduled_at", "title": "title", "added": "created_at"}

    def get_queryset(self):
        return selectors.live_classes_for(self.request.membership)

    def _out(self, items, **kwargs):
        return LiveClassSerializer(items, context={"membership": self.request.membership}, **kwargs)

    def list(self, request):
        qs = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(qs)
        return self.get_paginated_response(self._out(page, many=True).data)

    def retrieve(self, request, public_id):
        return Response(self._out(self.get_object()).data)

    def create(self, request):
        data = self.valid(LiveClassInput)
        course = data.pop("course")
        check_teaches(request, course)
        lc = services.schedule_live_class(course, actor=request.user, **data)
        lc = self.get_queryset().get(pk=lc.pk)
        return Response(self._out(lc).data, status=201)

    def partial_update(self, request, public_id):
        lc = self.get_object()
        data = self.valid(LiveClassEdit, partial=True)
        lc = services.update_live_class(lc, actor=request.user, **data)
        lc = self.get_queryset().get(pk=lc.pk)
        return Response(self._out(lc).data)

    def destroy(self, request, public_id):
        lc = self.get_object()
        if lc.status == LiveClass.Status.LIVE or lc.attendances.exists() or lc.recording_id:
            raise BusinessError("This live class has activity or a recording. Cancel it instead.")
        lc.delete()
        return Response(status=204)

    @action(detail=True, methods=["post"])
    def start(self, request, public_id):
        lc = services.start_live_class(self.get_object(), actor=request.user)
        lc = self.get_queryset().get(pk=lc.pk)
        return Response(self._out(lc).data)

    @action(detail=True, methods=["post"])
    def end(self, request, public_id):
        lc = services.end_live_class(self.get_object(), actor=request.user)
        lc = self.get_queryset().get(pk=lc.pk)
        return Response(self._out(lc).data)

    @action(detail=True, methods=["post"])
    def cancel(self, request, public_id):
        lc = services.cancel_live_class(self.get_object(), actor=request.user)
        lc = self.get_queryset().get(pk=lc.pk)
        return Response(self._out(lc).data)

    @action(detail=True, methods=["post"])
    def join(self, request, public_id):
        """A host's ticket to the room."""
        return Response(native.room_access(self.get_object(), request.membership, role=native.HOST))

    @action(detail=True, methods=["get"])
    def attendance(self, request, public_id):
        lc = self.get_object()
        rows = selectors.attendance_report(lc)
        return Response({"results": rows, "count": len(rows)})

    @action(detail=True, methods=["post"])
    def recording(self, request, public_id):
        lc = self.get_object()
        data = self.valid(LiveRecordingInput)
        material = services.attach_recording(lc, actor=request.user, **data)
        ctx = {"membership": request.membership}
        return Response(
            {
                **MaterialSerializer(material, context=ctx).data,
                "ready": material.ready,
                "chunk_size": files.CHUNK,
            },
            status=201,
        )


def _student_context(request, enrollments: list[Enrollment], live_classes: list[LiveClass]) -> dict:
    lessons_by_course = {e.course_id: lessons_by_id(course_tree(e.course, e)) for e in enrollments}
    att_map = {
        a.live_class_id: a
        for a in LiveAttendance.objects.filter(
            enrollment__in=enrollments, live_class__in=live_classes
        )
    }
    return {
        "membership": request.membership,
        "enrollments": {e.course_id: e for e in enrollments},
        "lessons_by_course": lessons_by_course,
        "attendances": att_map,
    }


def _student_live_class(request, live_class_id) -> tuple[Enrollment, LiveClass]:
    lc = get_object_or_404(
        LiveClass.objects.select_related(
            "academy", "course", "lesson__subject", "topic", "host", "recording"
        ),
        public_id=live_class_id,
    )
    enrollment = open_course(request, lc.course.public_id)
    return enrollment, lc


class MyLiveClassesView(APIView):
    """All live classes across a student's active courses."""

    required = {"get": ANY_MEMBER}

    def get(self, request):
        enrollments = [
            e
            for e in Enrollment.objects.filter(
                student=request.membership, status=Enrollment.Status.ACTIVE
            )
            .exclude(course__status="draft")
            .select_related("course", "plan", "academy")
            .prefetch_related("subject_accesses__subject", "subject_accesses__plan")
            if e.has_access
        ]
        if not enrollments:
            pages = DefaultPagination()
            page = pages.paginate_queryset(LiveClass.objects.none(), request, view=self)
            return pages.get_paginated_response(page)

        scope = Q()
        for e in enrollments:
            allowed = accessible_subject_ids(e)
            if allowed is None:
                scope |= Q(course_id=e.course_id)
            elif allowed:
                scope |= Q(course_id=e.course_id, lesson__subject_id__in=allowed)
        if not scope:
            pages = DefaultPagination()
            page = pages.paginate_queryset(LiveClass.objects.none(), request, view=self)
            return pages.get_paginated_response(page)

        qs = (
            LiveClass.objects.filter(
                scope,
                lesson__is_published=True,
                lesson__subject__is_published=True,
            )
            .exclude(topic__is_published=False)
            .select_related("academy", "course", "lesson__subject", "topic", "host", "recording")
            .order_by("-scheduled_at", "-id")
        )
        if status := request.query_params.get("status"):
            qs = qs.filter(status=status)
        pages = DefaultPagination()
        page = list(pages.paginate_queryset(qs, request, view=self))
        ctx = _student_context(request, enrollments, page)
        data = MyLiveClassSerializer(page, many=True, context=ctx).data
        return pages.get_paginated_response(data)


class MyCourseLiveClassesView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request, course_id):
        enrollment = open_course(request, course_id)
        qs = selectors.student_live_classes(enrollment)
        if lesson := request.query_params.get("lesson"):
            qs = qs.filter(lesson__public_id=lesson)
        if topic := request.query_params.get("topic"):
            qs = qs.filter(topic__public_id=topic)
        if status := request.query_params.get("status"):
            qs = qs.filter(status=status)
        pages = DefaultPagination()
        page = list(pages.paginate_queryset(qs, request, view=self))
        ctx = _student_context(request, [enrollment], page)
        data = MyLiveClassSerializer(page, many=True, context=ctx).data
        return pages.get_paginated_response(data)


class MyLiveClassDetailView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request, live_class_id):
        enrollment, lc = _student_live_class(request, live_class_id)
        ctx = _student_context(request, [enrollment], [lc])
        data = MyLiveClassSerializer(lc, context=ctx).data
        data["page_url"] = live_class_url(lc)  # the mobile app opens the class in the browser
        return Response(data)


class MyLiveClassJoinView(APIView):
    required = {"post": ANY_MEMBER}

    def post(self, request, live_class_id):
        enrollment, lc = _student_live_class(request, live_class_id)
        return Response(services.enter_room(lc, enrollment))
