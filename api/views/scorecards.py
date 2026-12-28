"""Score cards, which can be seen at any time, and the certificates the academy issues."""

from django.shortcuts import get_object_or_404
from rest_framework import exceptions, serializers
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from api.pagination import DefaultPagination
from api.permissions import ANY_MEMBER
from api.serializers import IdMixin, ReasonInput
from api.views.base import TenantViewSet
from api.views.exams import marks_of
from api.work_serializers import AssignmentMarksRow
from assignments.selectors import my_assignments
from certificates import selectors, services
from certificates.models import Certificate
from enrollments.models import Enrollment
from progress.selectors import percent, required_counts


class ScoreCardRow(IdMixin, serializers.ModelSerializer):
    """`id` is the enrolment."""

    student = serializers.CharField(source="student.user.full_name")
    student_email = serializers.CharField(source="student.user.email")
    course = serializers.SerializerMethodField()
    course_id = serializers.SerializerMethodField()
    done = serializers.IntegerField()
    has_certificate = serializers.BooleanField()

    class Meta:
        model = Enrollment
        fields = [
            "id", "student", "student_email", "course", "course_id", "status", "done",
            "has_certificate",
        ]  # fmt: skip
        read_only_fields = fields

    def get_course(self, obj) -> str:
        return obj.course.title if obj.course else obj.course_title

    def get_course_id(self, obj):
        return str(obj.course.public_id) if obj.course else None


class CertificateSerializer(IdMixin, serializers.ModelSerializer):
    academy = serializers.CharField(source="academy.name")

    class Meta:
        model = Certificate
        fields = ["id", "number", "student_name", "course_title", "issued_at", "academy"]
        read_only_fields = fields


def _rows(enrollments) -> list[dict]:
    totals = required_counts([e.course_id for e in enrollments if e.course_id is not None])
    rows = []
    for e in enrollments:
        if e.course_id is None and e.scorecard_snapshot:
            snap = e.scorecard_snapshot
            rows.append(
                {
                    **ScoreCardRow(e).data,
                    "done": snap.get("done", e.done),
                    "total": snap.get("total", 0),
                    "percent": snap.get("percent", 0),
                }
            )
        else:
            total = totals.get(e.course_id, 0)
            rows.append({**ScoreCardRow(e).data, "total": total, "percent": percent(e.done, total)})
    return rows


def _card(enrollment) -> Response:
    held = selectors.certificate_of(enrollment)
    marks = (
        enrollment.scorecard_snapshot
        if enrollment.course is None and enrollment.scorecard_snapshot
        else marks_of(enrollment)
    )
    return Response(
        {
            **_rows([enrollment])[0],
            "exams": marks.get("exams", []),
            "assignments": marks.get("assignments", []),
            "totals": marks.get("totals", {}),
            "certificate_enabled": enrollment.course.certificate_enabled
            if enrollment.course
            else bool(held),
            "certificate": {"number": held.number, "issued_at": held.issued_at} if held else None,
        }
    )


def _assignments(view, enrollment) -> Response:
    """Every assignment with its marks, a page at a time."""
    pages = DefaultPagination()
    page = pages.paginate_queryset(my_assignments(enrollment), view.request, view=view)
    return pages.get_paginated_response(AssignmentMarksRow(page, many=True).data)


def _certificate(enrollment, membership) -> Response:
    """Everything printed on the certificate. Only there once the academy has issued it."""
    held = selectors.certificate_of(enrollment)
    if held is None:
        raise exceptions.NotFound
    look = selectors.printed(held.design, held.academy, membership)
    return Response({**CertificateSerializer(held).data, **look})


class ScoreCardViewSet(TenantViewSet):
    required = {
        "list": "scorecard.view",
        "retrieve": "scorecard.view",
        "assignments": "scorecard.view",
        "certificate": "certificate.view",
        "issue": "certificate.issue",
        "revoke": "certificate.revoke",
    }
    search = ["student__user__full_name", "student__user__email", "course__title"]
    filters = {"course": "course__public_id", "status": "status"}
    sortable = {"student": "student__user__full_name", "added": "created_at"}

    def get_queryset(self):
        return selectors.score_cards_for(self.request.membership)

    def list(self, request):
        found = self.filter_queryset(self.get_queryset())
        wanted = request.query_params.get("certificate")
        if wanted in ("issued", "waiting"):
            found = found.filter(has_certificate=wanted == "issued")
        return self.get_paginated_response(_rows(self.paginate_queryset(found)))

    def retrieve(self, request, public_id):
        return _card(self.get_object())

    @action(detail=True, methods=["get"])
    def assignments(self, request, public_id):
        return _assignments(self, self.get_object())

    @action(detail=True, methods=["get"])
    def certificate(self, request, public_id):
        return _certificate(self.get_object(), request.membership)

    @action(detail=True, methods=["post"])
    def issue(self, request, public_id):
        services.issue(self.get_object(), actor=request.user)
        return Response(status=204)

    @action(detail=True, methods=["post"])
    def revoke(self, request, public_id):
        services.revoke(self.get_object(), actor=request.user, **self.valid(ReasonInput))
        return Response(status=204)


class MyScoreCardView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request, enrollment_id):
        mine = selectors.my_score_cards(request.membership)
        return _card(get_object_or_404(mine, public_id=enrollment_id))


class MyScoreCardAssignmentsView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request, enrollment_id):
        mine = selectors.my_score_cards(request.membership)
        return _assignments(self, get_object_or_404(mine, public_id=enrollment_id))


class MyCertificateView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request, enrollment_id):
        mine = selectors.my_score_cards(request.membership)
        return _certificate(get_object_or_404(mine, public_id=enrollment_id), request.membership)
