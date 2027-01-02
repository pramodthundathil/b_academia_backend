from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import exceptions
from rest_framework.decorators import action
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from api.pagination import DefaultPagination
from api.permissions import ANY_MEMBER
from api.views.base import SummaryMixin, TenantViewSet
from api.views.courses import check_teaches
from api.views.learn import check_subject_access, open_course
from api.work_serializers import (
    AssignmentSerializer,
    FeedbackInput,
    FileSerializer,
    GradeInput,
    MyAssignmentRow,
    MyAssignmentSerializer,
    SubmissionRow,
    SubmissionSerializer,
    WorkInput,
)
from assignments import selectors, services
from assignments.models import Assignment
from common import audit
from common.exceptions import BusinessError
from progress.selectors import has_progress


class AssignmentViewSet(SummaryMixin, TenantViewSet):
    required = {
        "list": "assignment.view",
        "summary": "assignment.view",
        "retrieve": "assignment.view",
        "create": "assignment.create",
        "partial_update": "assignment.update",
        "destroy": "assignment.update",
    }
    search = ["title", "subject__title", "subject__course__title"]
    filters = {
        "trainer": "subject__course__coursetrainer__trainer__public_id",
        "course": "subject__course__public_id",
        "subject": "subject__public_id",
        "lesson": "lesson__public_id",
    }
    sortable = {"title": "title", "due": "due_at"}
    by_subject = ["subject__course__title", "subject__course_id", "subject__order", "subject_id"]

    def states(self):
        return selectors.assignment_states()

    def get_queryset(self):
        return selectors.assignments_for(self.request.membership)

    def rows_to_count(self):
        return selectors.assignments_in_scope(self.request.membership)

    def list(self, request):
        return self.paginated(self.filter_queryset(self.get_queryset()), AssignmentSerializer)

    def retrieve(self, request, public_id):
        return Response(AssignmentSerializer(self.get_object()).data)

    def create(self, request):
        data = self.valid(AssignmentSerializer)
        subject = data.pop("subject")
        check_teaches(request, subject.course)
        made = services.create_assignment(subject, actor=request.user, **data)
        return Response(AssignmentSerializer(made).data, status=201)

    def partial_update(self, request, public_id):
        s = AssignmentSerializer(self.get_object(), data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        item, actor = s.instance, {"actor": request.user, "academy": request.academy}
        before = audit.snapshot(item, list(s.validated_data))
        with transaction.atomic():
            s.save()
            audit.record_update("assignment.updated", item, before, **actor)
        return Response(s.data)

    def destroy(self, request, public_id):
        item = self.get_object()
        if has_progress(item):
            raise BusinessError("Students have already worked on this. Hide it instead.")
        with transaction.atomic():
            audit.record("assignment.deleted", item, actor=request.user, academy=request.academy)
            item.delete()
        return Response(status=204)


class SubmissionViewSet(TenantViewSet):
    required = {
        "list": "assignment.view",
        "retrieve": "assignment.view",
        "grade": "assignment.grade",
        "send_back": "assignment.grade",
    }
    search = ["enrollment__student__user__full_name", "assignment__title"]
    filters = {
        "course": "assignment__subject__course__public_id",
        "assignment": "assignment__public_id",
        "enrollment": "enrollment__public_id",
        "student": "enrollment__student__public_id",
        "status": "status",
    }
    sortable = {"handed_in": "submitted_at"}

    def get_queryset(self):
        return selectors.submissions_for(self.request.membership)

    def _one(self, request) -> Response:
        item = self.get_object()
        context = {"membership": request.membership}
        return Response(SubmissionSerializer(item, context=context).data)

    def list(self, request):
        return self.paginated(self.filter_queryset(self.get_queryset()), SubmissionRow)

    def retrieve(self, request, public_id):
        return self._one(request)

    @action(detail=True, methods=["post"])
    def grade(self, request, public_id):
        services.grade(self.get_object(), actor=request.user, **self.valid(GradeInput))
        return self._one(request)

    @action(detail=True, methods=["post"], url_path="send-back")
    def send_back(self, request, public_id):
        services.send_back(self.get_object(), actor=request.user, **self.valid(FeedbackInput))
        return self._one(request)


# --- for students --------------------------------------------------------------------
class MyAssignmentsView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request, course_id):
        enrollment = open_course(request, course_id)
        rows = selectors.my_assignments(enrollment, request.query_params.get("show", ""))
        if subject := request.query_params.get("subject"):
            rows = rows.filter(subject__public_id=subject)
        pages = DefaultPagination()
        page = pages.paginate_queryset(rows, request, view=self)
        return pages.get_paginated_response(MyAssignmentRow(page, many=True).data)


def _mine(request, assignment_id):
    """(assignment, enrolment). Open at any time, whatever lessons they have finished."""
    found = get_object_or_404(
        Assignment.objects.select_related("subject__course"), public_id=assignment_id
    )
    enrollment = open_course(request, found.subject.course.public_id)
    check_subject_access(enrollment, found.subject_id)
    return get_object_or_404(selectors.my_assignments(enrollment), pk=found.pk), enrollment


class MyAssignmentView(APIView):
    required = {"get": ANY_MEMBER, "put": ANY_MEMBER}

    def get(self, request, assignment_id):
        assignment, _ = _mine(request, assignment_id)
        context = {"membership": request.membership}
        return Response(MyAssignmentSerializer(assignment, context=context).data)

    def put(self, request, assignment_id):
        s = WorkInput(data=request.data)
        s.is_valid(raise_exception=True)
        services.save_work(*_mine(request, assignment_id), **s.validated_data)
        return self.get(request, assignment_id)


def uploaded(request):
    file = request.FILES.get("file")
    if file is None:
        raise exceptions.ValidationError({"file": ["Choose a file."]})
    return file


class MyFilesView(APIView):
    required = {"post": ANY_MEMBER, "delete": ANY_MEMBER}
    parser_classes = [MultiPartParser]

    def post(self, request, assignment_id):
        item = services.add_file(*_mine(request, assignment_id), uploaded(request))
        context = {"membership": request.membership}
        return Response(FileSerializer(item, context=context).data, status=201)

    def delete(self, request, assignment_id, file_id):
        services.remove_file(*_mine(request, assignment_id), file_id)
        return Response(status=204)
