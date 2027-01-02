from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from api.live_serializers import (
    AttendanceSerializer,
    ChatSerializer,
    ClassRecordingSerializer,
    CourseAttendanceSerializer,
    LiveClassEdit,
    LiveClassInput,
    LiveClassSerializer,
    LiveRecordingInput,
    MyLiveClassSerializer,
    ParticipantSerializer,
    StaySerializer,
)
from api.pagination import DefaultPagination
from api.permissions import ANY_MEMBER, can
from api.serializers import MaterialSerializer
from api.views.base import SummaryMixin, TenantViewSet
from api.views.courses import check_teaches
from api.views.learn import open_course
from common import audit
from common.exceptions import BusinessError
from courses import files
from courses.selectors import courses_for
from enrollments.models import Enrollment
from enrollments.selectors import accessible_subject_ids
from live import native, selectors, services
from live.models import LiveAttendance, LiveClass
from live.tasks import live_class_url
from liveclass import duration, recordings
from liveclass import selectors as room_selectors
from liveclass import services as room_services
from liveclass.models import ClassRecording
from progress.selectors import course_tree, lessons_by_id


class LiveClassViewSet(SummaryMixin, TenantViewSet):
    required = {
        "summary": "live.view",
        "list": "live.view",
        "retrieve": "live.view",
        "create": "live.schedule",
        "update": "live.update",
        "partial_update": "live.update",
        "destroy": "live.cancel",
        "start": "live.host",
        "end": "live.host",
        "extend": "live.host",
        "cancel": "live.cancel",
        "join": "live.host",
        "attendance": "live.attendance_view",
        "stays": "live.attendance_view",
        "participants": "live.attendance_view",
        "remove": "live.host",
        "let_back": "live.host",
        "chat": "live.host",
        "recordings": "live.view",
        "recording": "live.host",
        "start_recording": "live.host",
        "stop_recording": "live.host",
    }
    search = ["title", "lesson__title", "topic__title", "course__title"]
    filters = {
        "course": "course__public_id",
        "subject": "lesson__subject__public_id",
        "lesson": "lesson__public_id",
        "topic": "topic__public_id",
        "host": "host__memberships__public_id",
        "status": "status",
    }
    sortable = {"scheduled": "scheduled_at", "title": "title", "added": "created_at"}
    by_subject = ["course__title", "course_id", "lesson__subject__order", "lesson__subject_id"]

    def states(self):
        return selectors.live_class_states()

    def get_queryset(self):
        return selectors.live_classes_for(self.request.membership)

    def rows_to_count(self):
        return selectors.live_classes_in_scope(self.request.membership)

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        days = self.request.query_params.get("ended_within", "")  # days
        if days.isascii() and days.isdigit() and len(days) < 5:
            queryset = queryset.filter(ended_at__gte=timezone.now() - timedelta(days=int(days)))
        return queryset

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

    def update(self, request, public_id):
        lc = self.get_object()
        data = self.valid(LiveClassInput)
        if data.pop("course") != lc.course:
            raise BusinessError("A live class cannot move to another course.")
        return self._save(lc, {"topic": None, **data})

    def partial_update(self, request, public_id):
        return self._save(self.get_object(), self.valid(LiveClassEdit, partial=True))

    def _save(self, lc, data):
        request = self.request
        lc = services.update_live_class(lc, actor=request.user, **data)
        lc = self.get_queryset().get(pk=lc.pk)
        return Response(self._out(lc).data)

    def destroy(self, request, public_id):
        lc = self.get_object()
        if (
            lc.status == LiveClass.Status.LIVE
            or lc.recording_id
            or lc.attendances.exists()
            or lc.participants.exists()
        ):
            raise BusinessError("This live class has activity or a recording. Cancel it instead.")
        with transaction.atomic():
            audit.record("live_class.deleted", lc, actor=request.user, academy=request.academy)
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
    def extend(self, request, public_id):
        """A few more minutes for a running class."""
        return Response(duration.extend(self.get_object(), actor=request.user))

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
        """Everyone who was there, and everyone who could have been."""
        rows = _students(room_selectors.class_attendance(self._class()), request)
        if status := request.query_params.get("status"):
            rows = rows.filter(result=status)
        rows = _sorted(rows, request, {"joined": "joined_at", "duration": "seconds"})
        return self.paginated(rows, AttendanceSerializer)

    @action(
        detail=True, methods=["get"], url_path="attendance/(?P<enrollment_id>[0-9a-f-]{36})/stays"
    )
    def stays(self, request, public_id, enrollment_id):
        lc = self._class()
        enrollment = get_object_or_404(Enrollment, course_id=lc.course_id, public_id=enrollment_id)
        return self.paginated(room_selectors.stays(lc, enrollment), StaySerializer)

    def _class(self):
        """For lists inside a class: ?search= is about the list, not about the class."""
        return get_object_or_404(self.get_queryset(), public_id=self.kwargs["public_id"])

    @action(detail=True, methods=["get"])
    def participants(self, request, public_id):
        rows = room_selectors.participants(self._class())
        if role := request.query_params.get("role"):
            rows = rows.filter(role=role)
        if request.query_params.get("removed") == "true":
            rows = rows.filter(removed_at__isnull=False)
        if text := request.query_params.get("search", "").strip()[:100]:
            rows = rows.filter(membership__user__full_name__icontains=text)
        return self.paginated(rows, ParticipantSerializer)

    @action(
        detail=True, methods=["post"], url_path="participants/(?P<member_id>[0-9a-f-]{36})/remove"
    )
    def remove(self, request, public_id, member_id):
        row = room_services.remove_student(self.get_object(), member_id, actor=request.user)
        return Response(ParticipantSerializer(row).data)

    @action(
        detail=True, methods=["post"], url_path="participants/(?P<member_id>[0-9a-f-]{36})/let-back"
    )
    def let_back(self, request, public_id, member_id):
        row = room_services.let_back(self.get_object(), member_id, actor=request.user)
        return Response(ParticipantSerializer(row).data)

    @action(detail=True, methods=["get"])
    def chat(self, request, public_id):
        rows = room_selectors.chat(self._class(), _message_id(request))
        return self.paginated(rows, ChatSerializer)

    @action(detail=True, methods=["get"])
    def recordings(self, request, public_id):
        """Made by the server. The teacher's own upload is `recording` on the class."""
        rows = room_selectors.recordings(self._class())
        return self.paginated(rows, ClassRecordingSerializer)

    @action(detail=True, methods=["post"], url_path="recordings/start")
    def start_recording(self, request, public_id):
        row = recordings.start(self.get_object(), actor=request.user)
        return Response(ClassRecordingSerializer(row).data, status=201)

    @action(detail=True, methods=["post"], url_path="recordings/stop")
    def stop_recording(self, request, public_id):
        row = recordings.stop(self.get_object(), actor=request.user)
        return Response(ClassRecordingSerializer(row).data)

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


def _uuid(request, name):
    if value := request.query_params.get(name):
        return serializers.UUIDField().run_validation(value)


def _message_id(request):
    return _uuid(request, "before")


def _in_order(live_classes, request):
    """Newest added first, unless a student asks for one part of the list, or for the schedule."""
    if pick := selectors.SHOWN.get(request.query_params.get("show", "")):
        return pick(live_classes)
    if request.query_params.get("ordering") == "-scheduled":
        return live_classes.order_by("-scheduled_at", "-id")
    return live_classes.order_by(selectors.NEWEST_FIRST)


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
        "removed": room_selectors.removed_from(request.membership, live_classes),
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


def _students(rows, request):
    if text := request.query_params.get("search", "").strip()[:100]:
        rows = rows.filter(
            Q(student__user__full_name__icontains=text) | Q(student__user__email__icontains=text)
        )
    return rows


def _sorted(rows, request, fields: dict[str, str]):
    """By name unless asked otherwise. Students without a value come last."""
    ordering = request.query_params.get("ordering", "")
    field = F({"student": "student__user__full_name", **fields}.get(ordering.lstrip("-"), ""))
    if not field.name:
        return rows.order_by("student__user__full_name", "pk")
    down = ordering.startswith("-")
    first = field.desc(nulls_last=True) if down else field.asc(nulls_last=True)
    return rows.order_by(first, "student__user__full_name", "pk")


class CourseAttendanceView(APIView):
    """How often each student of a course came to its live classes."""

    required = {"get": "live.attendance_view"}

    def get(self, request, course_id):
        course = get_object_or_404(courses_for(request.membership), public_id=course_id)
        rows = _sorted(
            _students(room_selectors.course_attendance(course), request),
            request,
            {"present": "present", "duration": "seconds", "last": "last_joined"},
        )
        pages = DefaultPagination()
        page = pages.paginate_queryset(rows, request, view=self)
        held = room_selectors.classes_held(course, page)
        data = CourseAttendanceSerializer(page, many=True, context={"held": held}).data
        return pages.get_paginated_response(data)


class RecordingPlaybackView(APIView):
    """A link to one recording, for those who may see the class. It works for four hours."""

    required = {"get": ANY_MEMBER}

    def get(self, request, recording_id):
        row = get_object_or_404(
            ClassRecording.objects.select_related("material", "live_class__course").filter(
                status=ClassRecording.Status.READY, material__ready=True
            ),
            public_id=recording_id,
        )
        lc = row.live_class
        staff = can(request, "live.view") and (
            selectors.live_classes_for(request.membership).filter(pk=lc.pk).exists()
        )
        if not staff:
            allowed, reason = selectors.student_live_access(
                lc, open_course(request, lc.course.public_id)
            )
            if not allowed:
                raise PermissionDenied(reason)
        return Response(
            {
                "link": files.link_for(row.material, request.membership),
                "title": row.material.title,
                "duration_seconds": row.duration_seconds,
            }
        )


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
        )
        if status := request.query_params.get("status"):
            qs = qs.filter(status=status)
        qs = _in_order(qs, request)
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
        if subject := _uuid(request, "subject"):
            qs = qs.filter(lesson__subject__public_id=subject)
        if topic := _uuid(request, "for_topic"):
            qs = selectors.for_topic(qs, topic)
        if status := request.query_params.get("status"):
            qs = qs.filter(status=status)
        qs = _in_order(qs, request)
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
        data["page_url"] = live_class_url(lc)
        # Our classroom, for inside the mobile app.
        data["app_url"] = f"{settings.WEB_URL}/app/live/{lc.public_id}"
        return Response(data)


class MyLiveClassJoinView(APIView):
    required = {"post": ANY_MEMBER}

    def post(self, request, live_class_id):
        enrollment, lc = _student_live_class(request, live_class_id)
        return Response(services.enter_room(lc, enrollment))


class MyLiveClassChatView(APIView):
    """For people who may be in the class: the messages from before they came."""

    required = {"get": ANY_MEMBER}

    def get(self, request, live_class_id):
        enrollment, lc = _student_live_class(request, live_class_id)
        services.check_student(lc, enrollment)
        pages = DefaultPagination()
        rows = room_selectors.chat(lc, _message_id(request))
        page = pages.paginate_queryset(rows, request, view=self)
        return pages.get_paginated_response(ChatSerializer(page, many=True).data)
