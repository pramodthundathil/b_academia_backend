"""How students are getting on, for the people who teach them."""

from datetime import timedelta

from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.views import APIView

from api.pagination import DefaultPagination
from api.serializers import (
    ProgressSerializer,
    ReasonInput,
    StudentProgressSerializer,
    TenantField,
)
from courses.models import Lesson
from courses.selectors import courses_for
from enrollments.models import Enrollment
from enrollments.selectors import enrollments_for
from progress import selectors, services

QUIET_DAYS = 7


class CourseProgressView(APIView):
    required = {"get": "progress.view_students"}

    def get(self, request, course_id):
        course = get_object_or_404(courses_for(request.membership), public_id=course_id)
        rows = Enrollment.objects.filter(course=course, status="active").select_related(
            "student__user"
        )
        if text := request.query_params.get("search", "").strip()[:100]:
            rows = rows.filter(
                Q(student__user__full_name__icontains=text)
                | Q(student__user__email__icontains=text)
            )
        rows = selectors.with_progress(rows)
        if request.query_params.get("activity") == "quiet":
            since = timezone.now() - timedelta(days=QUIET_DAYS)
            rows = rows.filter(Q(last_active=None) | Q(last_active__lt=since))
        order = {
            "progress": ["done"],
            "-progress": ["-done"],
            "active": ["last_active"],
            "-active": ["-last_active"],
            "-student": ["-student__user__full_name"],
        }.get(request.query_params.get("ordering"), ["student__user__full_name"])
        pages = DefaultPagination()
        page = pages.paginate_queryset(rows.order_by(*order, "id"), request, view=self)
        total = selectors.required_counts([course.pk]).get(course.pk, 0)
        data = StudentProgressSerializer(page, many=True).data
        for row in data:
            row["total"] = total
            row["percent"] = selectors.percent(row["done"], total)
        return pages.get_paginated_response(data)


def _enrollment(request, enrollment_id) -> Enrollment:
    mine = enrollments_for(request.membership)
    return get_object_or_404(mine, public_id=enrollment_id)


class StudentProgressView(APIView):
    required = {"get": "progress.view_students"}

    def get(self, request, enrollment_id):
        e = _enrollment(request, enrollment_id)
        return Response(
            {
                "student": e.student.user.full_name,
                "course": e.course.title,
                "course_id": e.course.public_id,
                **selectors.course_tree(e.course, e),
            }
        )


class StudentHistoryView(APIView):
    required = {"get": "progress.view_students"}

    def get(self, request, enrollment_id):
        pages = DefaultPagination()
        rows = selectors.history(_enrollment(request, enrollment_id))
        page = pages.paginate_queryset(rows, request, view=self)
        return pages.get_paginated_response(ProgressSerializer(page, many=True).data)


class UnlockInput(ReasonInput):
    enrollment = TenantField(Enrollment)


class UnlockView(APIView):
    required = {"post": "progress.override"}

    def post(self, request, lesson_id):
        s = UnlockInput(data=request.data)
        s.is_valid(raise_exception=True)
        lesson = get_object_or_404(
            Lesson.objects.filter(subject__course__in=courses_for(request.membership)),
            public_id=lesson_id,
        )
        services.unlock_lesson(lesson, actor=request.user, **s.validated_data)
        return Response(status=204)
