"""What a student sees: their own courses, and the topics inside them."""

from django.shortcuts import get_object_or_404
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from api.pagination import DefaultPagination
from api.permissions import ANY_MEMBER
from api.serializers import (
    EnrollmentSerializer,
    MaterialSerializer,
    MyPaymentSerializer,
    ProgressSerializer,
    WatchInput,
)
from api.views.courses import topic_detail
from courses import selectors, services
from courses.models import Material, Topic
from enrollments.models import Enrollment
from enrollments.selectors import open_enrollment, payments_by
from progress import selectors as progress
from progress.models import MaterialProgress
from progress.services import mark_opened, record_watched


class MyCoursesView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request):
        mine = (
            Enrollment.objects.filter(student=request.membership)
            .exclude(course__status="draft")
            .select_related("student__user", "course", "plan")
        )
        pages = DefaultPagination()
        page = pages.paginate_queryset(progress.with_progress(mine), request, view=self)
        totals = progress.required_counts([e.course_id for e in page])
        rows = [
            {
                **EnrollmentSerializer(e).data,
                "description": e.course.description,
                "percent": progress.percent(e.done, totals.get(e.course_id, 0)),
                "last_active": e.last_active,
            }
            for e in page
        ]
        return pages.get_paginated_response(rows)


class MyPaymentsView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request):
        pages = DefaultPagination()
        page = pages.paginate_queryset(payments_by(request.membership), request, view=self)
        return pages.get_paginated_response(MyPaymentSerializer(page, many=True).data)


def open_course(request, course_id) -> Enrollment:
    enrollment = open_enrollment(request.membership, course_id)
    if enrollment is None:
        raise PermissionDenied("You do not have access to this course now. Ask your academy.")
    return enrollment


def _check_unlocked(enrollment: Enrollment, topic_id) -> None:
    lesson, _ = progress.find_topic(progress.course_tree(enrollment.course, enrollment), topic_id)
    if lesson is None:
        raise PermissionDenied("This topic is not open now.")
    if lesson["state"] == "locked":
        raise PermissionDenied(
            f"Finish {lesson['locked_by']} first to open {lesson['title']}.", "lesson_locked"
        )


class MyCourseView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request, course_id):
        enrollment = open_course(request, course_id)
        course = enrollment.course
        items = selectors.materials(course=course, topic=None)[: services.MAX_ITEMS]
        context = {"membership": request.membership}
        return Response(
            {
                "enrollment_id": enrollment.public_id,
                "title": course.title,
                "description": course.description,
                "access_expires_at": enrollment.access_expires_at,
                **progress.course_tree(course, enrollment),
                "materials": MaterialSerializer(items, many=True, context=context).data,
            }
        )


class MyTopicView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request, course_id, topic_id):
        enrollment = open_course(request, course_id)
        mine = Topic.objects.filter(lesson__subject__course=enrollment.course)
        topic = get_object_or_404(mine, public_id=topic_id)
        _check_unlocked(enrollment, topic.public_id)
        data = topic_detail(topic, request.membership)
        seen = {
            str(row.material.public_id): {
                "percent": row.percent,
                "position": row.position,
                "ranges": row.ranges,
                "completed": row.completed_at is not None,
            }
            for row in MaterialProgress.objects.filter(
                enrollment=enrollment, material__topic=topic
            ).select_related("material")
        }
        for item in data["materials"]:
            item["progress"] = seen.get(item["id"])
        return Response(data)


class MyHistoryView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request, course_id):
        pages = DefaultPagination()
        rows = progress.history(open_course(request, course_id))
        page = pages.paginate_queryset(rows, request, view=self)
        return pages.get_paginated_response(ProgressSerializer(page, many=True).data)


def _open_material(request, material_id) -> tuple[Enrollment, Material]:
    material = get_object_or_404(
        Material.objects.select_related("course", "topic"), public_id=material_id, ready=True
    )
    enrollment = open_course(request, material.course.public_id)
    if material.topic:
        _check_unlocked(enrollment, material.topic.public_id)
    return enrollment, material


class OpenedView(APIView):
    required = {"post": ANY_MEMBER}

    def post(self, request, material_id):
        row = mark_opened(*_open_material(request, material_id))
        return Response({"completed": row.completed_at is not None})


class WatchedView(APIView):
    """Reports from the video player, about every ten seconds."""

    required = {"post": ANY_MEMBER}

    def post(self, request, material_id):
        s = WatchInput(data=request.data)
        s.is_valid(raise_exception=True)
        row = record_watched(*_open_material(request, material_id), **s.validated_data)
        return Response({"percent": row.percent, "completed": row.completed_at is not None})
