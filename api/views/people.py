import csv
import io

from django.db.models import Count
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from api.serializers import (
    AssignRoleInput,
    EditPersonInput,
    MemberSerializer,
    NewPersonInput,
    PersonInput,
    RoleInput,
    RoleSerializer,
)
from api.views.base import TenantViewSet
from courses.selectors import is_trainer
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
    required = _required("trainer")


class StudentViewSet(PeopleViewSet):
    kind = "student"
    required = {**_required("student"), "import_csv": "student.import"}

    def get_queryset(self):
        students = super().get_queryset()
        if is_trainer(self.request.membership):
            mine = self.request.membership
            students = students.filter(enrollments__course__coursetrainer__trainer=mine).distinct()
        return students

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

    def get_queryset(self):
        return (
            Role.objects.annotate(people=Count("membership"))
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
