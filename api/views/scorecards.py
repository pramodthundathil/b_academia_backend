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
from api.views.certificates import KindInput, kind_in
from api.views.exams import marks_of
from api.work_serializers import AssignmentMarksRow
from assignments.selectors import my_assignments
from certificates import selectors, services
from certificates.models import Certificate, PaperKind, PaperRequest
from courses.selectors import trainer_names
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
        fields = [
            "id", "kind", "number", "student_name", "course_title", "issued_at", "academy", "marks",
        ]  # fmt: skip
        read_only_fields = fields


class PaperRequestRow(IdMixin, serializers.ModelSerializer):
    enrollment_id = serializers.UUIDField(source="enrollment.public_id")
    student = serializers.CharField(source="enrollment.student.user.full_name")
    course = serializers.SerializerMethodField()
    trainer_names = serializers.SerializerMethodField()

    class Meta:
        model = PaperRequest
        fields = [
            "id", "enrollment_id", "student", "course", "trainer_names", "kind", "status", "note",
            "reply", "created_at", "decided_at",
        ]  # fmt: skip
        read_only_fields = fields

    def get_course(self, obj) -> str:
        e = obj.enrollment
        return e.course.title if e.course else e.course_title

    def get_trainer_names(self, obj) -> list[str]:
        return trainer_names(obj.enrollment.course)


class AskInput(KindInput):
    kind = serializers.ChoiceField(PaperKind.choices)
    note = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")


class AnswerInput(serializers.Serializer):
    approve = serializers.BooleanField()
    reply = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")

    def validate(self, data):
        if not data["approve"] and not data["reply"]:
            raise serializers.ValidationError({"reply": ["Say why."]})
        return data


class RevokeInput(KindInput, ReasonInput):
    pass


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


def _paper_state(paper: dict) -> dict:
    """What the student holds of one kind, and what they are waiting for."""
    held, asked = paper["held"], paper["request"]
    return {
        "held": {"number": held.number, "issued_at": held.issued_at} if held else None,
        "request": {
            "id": asked.public_id,
            "status": asked.status,
            "note": asked.note,
            "reply": asked.reply,
            "created_at": asked.created_at,
        }
        if asked
        else None,
    }


def _card(enrollment) -> Response:
    papers = {k: _paper_state(v) for k, v in selectors.papers_of(enrollment).items()}
    held = papers[PaperKind.CERTIFICATE]["held"]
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
            "certificate": held,
            "papers": papers,
        }
    )


def _assignments(view, enrollment) -> Response:
    """Every assignment with its marks, a page at a time."""
    pages = DefaultPagination()
    page = pages.paginate_queryset(my_assignments(enrollment), view.request, view=view)
    return pages.get_paginated_response(AssignmentMarksRow(page, many=True).data)


def _certificate(enrollment, request) -> Response:
    """Everything printed on the certificate, or with ?kind=scorecard on the score card. Only
    there once the academy has issued it."""
    held = selectors.certificate_of(enrollment, kind_in(request.query_params))
    if held is None:
        raise exceptions.NotFound
    look = selectors.printed(held.design, held.academy, request.membership, held.kind)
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
    filters = {
        "course": "course__public_id",
        "student": "student__public_id",
        "status": "status",
    }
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
        return _certificate(self.get_object(), request)

    @action(detail=True, methods=["post"])
    def issue(self, request, public_id):
        services.issue(self.get_object(), actor=request.user, kind=kind_in(request.data))
        return Response(status=204)

    @action(detail=True, methods=["post"])
    def revoke(self, request, public_id):
        services.revoke(self.get_object(), actor=request.user, **self.valid(RevokeInput))
        return Response(status=204)


class PaperRequestViewSet(TenantViewSet):
    """Certificates and score cards students asked for."""

    required = {"list": "certificate.issue", "decide": "certificate.issue"}
    search = ["enrollment__student__user__full_name", "enrollment__course__title"]
    filters = {"course": "enrollment__course__public_id", "status": "status", "kind": "kind"}
    sortable = {"added": "created_at"}

    def get_queryset(self):
        return selectors.paper_requests_for(self.request.membership)

    def list(self, request):
        return self.paginated(self.filter_queryset(self.get_queryset()), PaperRequestRow)

    @action(detail=True, methods=["post"])
    def decide(self, request, public_id):
        services.decide_request(self.get_object(), actor=request.user, **self.valid(AnswerInput))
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
        return _certificate(get_object_or_404(mine, public_id=enrollment_id), request)


class MyPaperRequestView(APIView):
    required = {"post": ANY_MEMBER}

    def post(self, request, enrollment_id):
        mine = get_object_or_404(
            selectors.my_score_cards(request.membership), public_id=enrollment_id
        )
        s = AskInput(data=request.data)
        s.is_valid(raise_exception=True)
        services.request_paper(mine, **s.validated_data)
        return Response(status=204)
