import csv
import io

from django.db.models import Count, F, Q
from django.shortcuts import get_object_or_404
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from api.live_serializers import StudentClassSerializer
from api.permissions import can
from api.serializers import (
    ActivitySerializer,
    AssignRoleInput,
    AuditSerializer,
    EditPersonInput,
    MemberSerializer,
    NewPersonInput,
    PersonInput,
    RoleInput,
    RoleSerializer,
)
from api.views.base import TenantViewSet
from courses.selectors import is_trainer
from progress import selectors as progress
from progress import student_report, trainer_report
from rbac import members
from rbac.catalog import CATALOG
from rbac.models import Role
from rbac.selectors import people

MAX_IMPORT_ROWS = 500
MAX_IMPORT_BYTES = 1024 * 1024


class PeopleViewSet(TenantViewSet):
    kind = ""
    search = ["user__full_name", "user__email", "user__phone"]
    filters = {"status": "status"}
    sortable = {"name": "user__full_name", "added": "created_at"}

    def get_queryset(self):
        return people(self.kind)

    def list(self, request):
        return self.paginated(self.filter_queryset(self.get_queryset()), MemberSerializer)

    def retrieve(self, request, public_id):
        return Response(MemberSerializer(self.get_object()).data)

    def create(self, request):
        person = self.valid(NewPersonInput)
        role = person.pop("role", None)
        [member] = members.add_people(
            request.academy, actor=request.membership, kind=self.kind, people=[person], role=role
        )
        return Response(MemberSerializer(member).data, status=201)

    def partial_update(self, request, public_id):
        member = self.get_object()
        members.update_person(
            member, actor=request.membership, **{"phone": None, **self.valid(EditPersonInput)}
        )
        return Response(MemberSerializer(member).data)

    @action(detail=True, methods=["post"])
    def suspend(self, request, public_id):
        member = members.set_status(self.get_object(), actor=request.membership, active=False)
        return Response(MemberSerializer(member).data)

    @action(detail=True, methods=["post"])
    def activate(self, request, public_id):
        member = members.set_status(self.get_object(), actor=request.membership, active=True)
        return Response(MemberSerializer(member).data)

    @action(detail=True, methods=["post"], url_path="resend-invite")
    def resend_invite(self, request, public_id):
        members.resend_invite(self.get_object(), actor=request.membership)
        return Response(status=204)


def _required(kind: str) -> dict:
    return {
        "list": f"{kind}.view",
        "retrieve": f"{kind}.view",
        "create": f"{kind}.create",
        "resend_invite": f"{kind}.create",
        "partial_update": f"{kind}.update",
        "suspend": f"{kind}.suspend",
        "activate": f"{kind}.suspend",
    }


class StaffViewSet(PeopleViewSet):
    kind = "staff"
    required = {**_required("staff"), "assign_role": "role.assign"}

    @action(detail=True, methods=["post"], url_path="assign-role")
    def assign_role(self, request, public_id):
        role = self.valid(AssignRoleInput)["role"]
        member = members.assign_role(self.get_object(), role, actor=request.membership)
        return Response(MemberSerializer(member).data)


class TrainerViewSet(PeopleViewSet):
    kind = "trainer"
    required = {
        **_required("trainer"),
        "summary": "trainer.view",  # each part needs its own permission as well
        "courses": "course.view",
        "students": "progress.view_students",
        "audit": "report.view",
    }

    def _trainer(self):
        if not can(self.request, "trainer.view"):
            raise PermissionDenied
        # Not get_object(): that would use ?search= to look for the trainer.
        return get_object_or_404(self.get_queryset(), public_id=self.kwargs["public_id"])

    @action(detail=True, methods=["get"])
    def summary(self, request, public_id):
        """The numbers on a trainer's page. A part the reader may not see is left out."""
        trainer, reader = self._trainer(), request.membership
        taught = trainer_report.taught_by(reader, trainer)
        data = {}
        if can(request, "course.view"):
            data["courses"] = trainer_report.course_totals(taught)
            data["files"] = trainer_report.file_totals(reader, trainer)
        if can(request, "live.view"):
            data["classes"] = trainer_report.class_totals(reader, trainer)
        if can(request, "progress.view_students"):
            data["students"] = trainer_report.student_totals(taught)
        if can(request, "assignment.view"):
            data["assignments"] = trainer_report.assignment_totals(taught, trainer)
        if can(request, "exam.view"):
            data["exams"] = trainer_report.exam_totals(taught, trainer)
        return Response(data)

    @action(detail=True, methods=["get"])
    def courses(self, request, public_id):
        trainer = self._trainer()
        taught = trainer_report.taught_by(request.membership, trainer)
        page = self.paginate_queryset(trainer_report.courses(taught))
        return self.get_paginated_response(trainer_report.course_rows(page, trainer))

    @action(detail=True, methods=["get"])
    def students(self, request, public_id):
        taught = trainer_report.taught_by(request.membership, self._trainer())
        rows = trainer_report.students(request.membership, taught)
        if text := request.query_params.get("search", "").strip()[:100]:
            rows = rows.filter(
                Q(student__user__full_name__icontains=text)
                | Q(student__user__email__icontains=text)
                | Q(course__title__icontains=text)
            )
        ordering = request.query_params.get("ordering", "")
        active = F("last_active")
        order = {
            "active": active.asc(nulls_first=True),
            "-active": active.desc(nulls_last=True),
            "-student": "-student__user__full_name",
        }.get(ordering, "student__user__full_name")
        page = self.paginate_queryset(rows.order_by(order, "id"))
        found = student_report.course_rows(page)
        for row, e in zip(found, page, strict=True):
            row["student"] = e.student.user.full_name
            row["student_id"] = e.student.public_id
            row["student_email"] = e.student.user.email
        return self.get_paginated_response(found)

    @action(detail=True, methods=["get"])
    def audit(self, request, public_id):
        area = request.query_params.get("area", "")
        page = self.paginate_queryset(trainer_report.audit_log(self._trainer(), area))
        context = {"labels": trainer_report.audit_labels(page)}
        return self.get_paginated_response(AuditSerializer(page, many=True, context=context).data)


class StudentViewSet(PeopleViewSet):
    kind = "student"
    required = {
        **_required("student"),
        "import_csv": "student.import",
        "summary": "student.view",  # each part needs its own permission as well
        "courses": "progress.view_students",
        "activity": "progress.view_students",
        "attendance": "live.attendance_view",
    }

    def get_queryset(self):
        students = super().get_queryset()
        if is_trainer(self.request.membership):
            mine = self.request.membership
            students = students.filter(enrollments__course__coursetrainer__trainer=mine).distinct()
        return students

    def _enrollments(self):
        """Of this student, those the reader may see."""
        # Not get_object(): that would use ?search= and ?status= to look for the student.
        student = get_object_or_404(self.get_queryset(), public_id=self.kwargs["public_id"])
        return student_report.student_enrollments(self.request.membership, student)

    def _search(self, rows, *fields):
        text = self.request.query_params.get("search", "").strip()[:100]
        match = Q()
        for field in fields if text else ():
            match |= Q(**{f"{field}__icontains": text})
        return rows.filter(match)

    @action(detail=True, methods=["get"])
    def summary(self, request, public_id):
        """The numbers on a student's page. A part the reader may not see is left out. Fees are
        for the academy only, whatever a trainer's role allows."""
        mine = self._enrollments()
        data = {}
        if can(request, "progress.view_students"):
            data["progress"] = student_report.progress_totals(mine)
        if can(request, "exam.view"):
            data["exams"] = student_report.exam_totals(mine)
        if can(request, "assignment.view"):
            data["assignments"] = student_report.assignment_totals(mine)
        if can(request, "live.attendance_view"):
            data["attendance"] = student_report.attendance_totals(mine)
        if can(request, "payment.view") and not is_trainer(request.membership):
            data["fees"] = student_report.fee_totals(mine)
        return Response(data)

    @action(detail=True, methods=["get"])
    def courses(self, request, public_id):
        page = self.paginate_queryset(progress.with_progress(self._enrollments()))
        return self.get_paginated_response(student_report.course_rows(page))

    @action(detail=True, methods=["get"])
    def activity(self, request, public_id):
        rows = self._search(
            student_report.activity(self._enrollments()),
            "material__title",
            "material__course__title",
        )
        return self.paginated(rows, ActivitySerializer)

    @action(detail=True, methods=["get"])
    def attendance(self, request, public_id):
        rows = student_report.attendance(self._enrollments())
        rows = self._search(rows, "title", "course__title")
        if status := request.query_params.get("status"):
            rows = rows.filter(result=status)
        return self.paginated(rows, StudentClassSerializer)

    @action(detail=False, methods=["post"], url_path="import")
    def import_csv(self, request):
        """Invite students from a CSV with the columns full_name, email and phone."""
        upload = request.FILES.get("file")
        if upload is None:
            raise ValidationError({"file": ["Choose a CSV file."]})
        if upload.size > MAX_IMPORT_BYTES:
            raise ValidationError({"file": ["The file is larger than 1 MB."]})
        try:
            reader = csv.DictReader(io.StringIO(upload.read().decode("utf-8-sig")))
            rows = [r for r in reader if any(isinstance(v, str) and v.strip() for v in r.values())]
        except (UnicodeDecodeError, csv.Error):
            raise ValidationError({"file": ["Save the file as CSV (UTF-8)."]}) from None
        if not {"full_name", "email"} <= set(reader.fieldnames or []):
            raise ValidationError({"file": ["The first row must be: full_name,email,phone"]})
        if not rows:
            raise ValidationError({"file": ["The file has no students."]})
        if len(rows) > MAX_IMPORT_ROWS:
            raise ValidationError({"file": [f"Import up to {MAX_IMPORT_ROWS} students at a time."]})
        problems, valid, seen = [], [], set()
        for number, row in enumerate(rows, start=2):
            s = PersonInput(data={k: (row.get(k) or "").strip() for k in PersonInput().fields})
            if not s.is_valid():
                text = "; ".join(f"{k}: {v[0]}" for k, v in s.errors.items())
                problems.append(f"Row {number}: {text}")
                continue
            email = s.validated_data["email"].lower()
            if email in seen:
                problems.append(f"Row {number}: {email} appears twice.")
            seen.add(email)
            valid.append(s.validated_data)
        if problems:
            raise ValidationError({"file": problems[:20]})
        created = members.add_people(
            request.academy, actor=request.membership, kind="student", people=valid
        )
        return Response({"created": len(created)}, status=201)


class RoleViewSet(TenantViewSet):
    required = {
        "list": "role.view",
        "create": "role.create",
        "partial_update": "role.update",
        "destroy": "role.delete",
    }
    search = ["name"]
    filters = {"id": "public_id"}

    def get_queryset(self):
        roles = Role.objects.all()
        if self.request.query_params.get("for") == "staff":
            roles = roles.exclude(base_type__in=[Role.BaseType.STUDENT, Role.BaseType.TRAINER])
        elif self.request.query_params.get("for") == "work":
            roles = roles.exclude(base_type=Role.BaseType.STUDENT)
        return (
            roles.annotate(people=Count("membership"))
            .prefetch_related("permissions")
            .order_by("-is_system", "id")
        )

    def list(self, request):
        return self.paginated(self.filter_queryset(self.get_queryset()), RoleSerializer)

    def _save(self, request, role=None) -> Response:
        data = self.valid(RoleInput)
        if unknown := set(data["permissions"]) - set(CATALOG):
            raise ValidationError({"permissions": [f"Unknown: {', '.join(sorted(unknown))}"]})
        role = members.save_role(
            request.academy,
            actor=request.membership,
            name=data["name"],
            codenames=data["permissions"],
            role=role,
        )
        return Response({"id": str(role.public_id), "name": role.name})

    def create(self, request):
        response = self._save(request)
        response.status_code = 201
        return response

    def partial_update(self, request, public_id):
        return self._save(request, self.get_object())

    def destroy(self, request, public_id):
        members.delete_role(self.get_object(), actor=request.membership)
        return Response(status=204)


class PermissionCatalogView(APIView):
    """The fixed list of permissions, grouped by module."""

    required = {"get": "role.view"}

    def get(self, request):
        groups: dict[str, list[str]] = {}
        for codename, module in CATALOG.items():
            groups.setdefault(module, []).append(codename)
        return Response([{"module": m, "permissions": p} for m, p in groups.items()])
