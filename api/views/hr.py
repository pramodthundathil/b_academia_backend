"""The HR panel, and "My HR", where everyone who works at the academy sees their own."""

import csv
import io

from django.db import transaction
from django.db.models import (
    Count,
    IntegerField,
    OuterRef,
    ProtectedError,
    RestrictedError,
    Subquery,
)
from django.db.models.functions import Coalesce
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from api import hr_flow_serializers as f
from api import hr_serializers as s
from api.permissions import ANY_MEMBER, can
from api.views.base import SummaryMixin, TenantViewSet
from common import audit
from common.dates import financial_year
from common.exceptions import BusinessError
from hr import approvals, expenses, leave, payroll, people, reports, selectors
from hr.models import (
    Attendance,
    Department,
    Employee,
    ExpenseCategory,
    Holiday,
    LeaveRequest,
    LeaveType,
    PayComponent,
    PayslipLine,
)
from hr.rules import settings_of, today
from ledger import payouts
from rbac.models import Role

PANEL = (
    "staff.view", "employee.view_private", "salary.view", "payroll.view", "staff_leave.view",
    "staff_attendance.manage", "expense.view", "hr.manage", "approval.override",
    "hr_request.view", "loan.view", "letter.manage", "recruitment.manage", "performance.manage",
    "training.manage", "asset.manage", "hr_notice.manage", "feedback.view",
)  # fmt: skip


class HrViewSet(TenantViewSet):
    has_approval = False  # its rows are requests that someone has to agree to
    payout = ""  # the kind of payment that Accounts makes for its rows

    def one(self):
        """Not get_object(): that would use the list's filters to look for it."""
        found = self.get_queryset().filter(public_id=self.kwargs["public_id"]).first()
        if found is None:
            raise NotFound
        return found

    def need(self, *codenames: str) -> None:
        if not all(can(self.request, c) for c in codenames):
            raise PermissionDenied

    def many(self, queryset, serializer):
        page = self.paginate_queryset(self.filter_queryset(queryset))
        self._attach(page)
        context = {"membership": self.request.membership}
        return self.get_paginated_response(serializer(page, many=True, context=context).data)

    def _attach(self, rows: list) -> None:
        if self.has_approval:
            approvals.attach(rows)
        if self.payout:
            payouts.attach(self.payout, rows)

    def out(self, serializer, item, status=200) -> Response:
        self._attach([item])
        context = {"membership": self.request.membership}
        return Response(serializer(item, context=context).data, status=status)


class DashboardView(APIView):
    required = {"get": PANEL}

    def get(self, request):
        found = selectors.dashboard(request.academy, lambda c: can(request, c))
        found["numbers"]["to_approve"] = approvals.waiting_for(request.membership).count()
        return Response(found)


class ReportView(APIView):
    required = {"get": "staff.view"}

    def get(self, request):
        return Response(reports.overview(request.academy, lambda c: can(request, c)))


def asked_day(request, name: str):
    """A date in the query, today when left out."""
    asked = request.query_params.get(name)
    if not asked:
        return today(request.academy)
    try:
        return serializers.DateField().run_validation(asked)
    except ValidationError as error:
        raise ValidationError({name: error.detail}) from None


# --- employees -----------------------------------------------------------------------------
class EmployeeViewSet(SummaryMixin, HrViewSet):
    required = {
        "list": ("staff.view", "salary.manage", "staff_leave.decide", "expense.decide"),
        "summary": "staff.view",
        "retrieve": "staff.view",
        "create": "staff.create",
        "partial_update": "staff.update",
        "private": "employee.view_private",
        "set_private": "employee.manage_private",
        "access": "staff.create",
        "exit": "staff.suspend",
        "undo_exit": "staff.suspend",
        "salaries": "salary.view",
        "set_salary": "salary.manage",
        "balances": "staff_leave.view",
        "adjust_leave": "staff_leave.decide",
        "gratuity": "salary.view",
        "ask_gratuity": "payroll.pay",
        "confirm": "staff.update",
        "attendance": ("staff_attendance.manage", "staff_leave.view"),
    }
    search = ["shown_name", "shown_email", "shown_phone", "code", "job_title"]
    filters = {"department": "department__public_id", "type": "type", "id": "public_id"}
    sortable = {"name": "shown_name", "joined": "joined_on", "code": "code"}

    def states(self):
        return selectors.employee_states(self.request.academy)

    def get_queryset(self):
        return selectors.employees()

    def list(self, request):
        return self.many(self.get_queryset(), s.EmployeeSerializer)

    def retrieve(self, request, public_id):
        return self.out(s.EmployeeSerializer, self.one())

    def _again(self, employee, status=200):
        return self.out(s.EmployeeSerializer, self.get_queryset().get(pk=employee.pk), status)

    def _may_give(self, role: Role | None) -> None:
        if role and role.base_type == Role.BaseType.TRAINER:
            self.need("trainer.create")

    def create(self, request):
        data = self.valid(s.NewEmployeeInput)
        self._may_give(data.get("role"))
        found = people.add_employee(request.academy, actor=request.membership, **data)
        return self._again(found, 201)

    def partial_update(self, request, public_id):
        data = self.valid(s.EmployeeInput, partial=True)
        return self._again(people.update_employee(self.one(), actor=request.membership, **data))

    @action(detail=True, methods=["get"])
    def private(self, request, public_id):
        return Response(s.PrivateSerializer(self.one()).data)

    @private.mapping.patch
    def set_private(self, request, public_id):
        data = self.valid(s.PrivateSerializer, partial=True)
        found = people.update_private(self.one(), actor=request.membership, **data)
        return Response(s.PrivateSerializer(found).data)

    @action(detail=True, methods=["post"])
    def access(self, request, public_id):
        """Let someone sign in who could not until now."""
        data = self.valid(s.AccessInput)
        self._may_give(data["role"])
        return self._again(people.give_access(self.one(), actor=request.membership, **data))

    @action(detail=True, methods=["post"])
    def confirm(self, request, public_id):
        """Their probation is over, and they stay."""
        day = self.valid(f.DayInput)["day"]
        return self._again(people.confirm(self.one(), actor=request.membership, day=day))

    @action(detail=True, methods=["get"])
    def attendance(self, request, public_id):
        return Response(leave.month_of(self.one(), asked_day(request, "month")))

    @action(detail=True, methods=["post"])
    def exit(self, request, public_id):
        data = self.valid(s.ExitInput)
        return self._again(people.record_exit(self.one(), actor=request.membership, **data))

    @action(detail=True, methods=["post"], url_path="undo-exit")
    def undo_exit(self, request, public_id):
        return self._again(people.undo_exit(self.one(), actor=request.membership))

    @action(detail=True, methods=["get"])
    def salaries(self, request, public_id):
        rows = self.one().salaries.select_related("by_user").prefetch_related("lines__component")
        return self.paginated(rows, s.SalarySerializer)

    @salaries.mapping.post
    def set_salary(self, request, public_id):
        data = self.valid(s.SalaryInput)
        found = people.set_salary(self.one(), actor=request.membership, **data)
        return self.out(s.SalarySerializer, found, 201)

    @action(detail=True, methods=["get"], url_path="leave-balances")
    def balances(self, request, public_id):
        return Response(leave_left(self.one()))

    @balances.mapping.post
    def adjust_leave(self, request, public_id):
        data = self.valid(s.AdjustInput)
        employee = self.one()
        rules = settings_of(request.academy)
        now = leave.leave_year(rules, today(request.academy))
        if data.setdefault("year", now) not in (now, now + 1):
            raise ValidationError({"year": ["Only this leave year or the next can be changed."]})
        leave.adjust(employee, actor=request.membership, **data)
        return Response(leave_left(employee))

    @action(detail=True, methods=["get"])
    def gratuity(self, request, public_id):
        return self._gratuity()

    def _gratuity(self, status=200):
        [found] = payroll.gratuity_due([self.one()], self.request.academy)
        payouts.attach("gratuity", [found[0]])
        context = {"membership": self.request.membership}
        return Response(s.GratuitySerializer(found, context=context).data, status=status)

    @gratuity.mapping.post
    def ask_gratuity(self, request, public_id):
        data = self.valid(s.GratuityInput)
        payroll.ask_gratuity(self.one(), actor=request.membership, **data)
        return self._gratuity(201)


def leave_left(employee: Employee) -> list:
    """This leave year's balances. There are only as many as the academy has kinds of leave."""
    rules = settings_of(employee.academy)
    year = leave.leave_year(rules, today(employee.academy))
    return s.BalanceSerializer(leave.balances(employee, year, rules), many=True).data


class GratuityViewSet(HrViewSet):
    """What everyone would get if they left today."""

    required = {"list": "salary.view"}
    search = ["shown_name", "code"]
    sortable = {"name": "shown_name", "joined": "joined_on"}

    def states(self):
        return selectors.employee_states(self.request.academy)

    def get_queryset(self):
        return selectors.employees().select_related(
            "membership__user", "membership__role", "department", "gratuity"
        )

    def list(self, request):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        rows = payroll.gratuity_due(payouts.attach("gratuity", page), request.academy)
        context = {"membership": request.membership}
        found = s.GratuitySerializer(rows, many=True, context=context)
        return self.get_paginated_response(found.data)


class DocumentViewSet(SummaryMixin, HrViewSet):
    required = {
        "list": "employee.view_private",
        "summary": "employee.view_private",
        "create": "employee.manage_private",
        "destroy": "employee.manage_private",
    }
    parser_classes = [MultiPartParser]
    search = ["employee__full_name", "employee__membership__user__full_name", "title", "file_name"]
    filters = {"employee": "employee__public_id", "kind": "kind"}
    sortable = {"expires": "expires_on", "added": "created_at"}

    def states(self):
        return selectors.document_states(self.request.academy)

    def get_queryset(self):
        return selectors.documents()

    def list(self, request):
        return self.many(self.get_queryset(), s.DocumentSerializer)

    def create(self, request):
        found = people.add_document(actor=request.membership, **self.valid(s.DocumentInput))
        return self.out(s.DocumentSerializer, found, 201)

    def destroy(self, request, public_id):
        people.remove_document(self.one(), actor=request.membership)
        return Response(status=204)


# --- leave and attendance ---------------------------------------------------------------------
class LeaveViewSet(SummaryMixin, HrViewSet):
    has_approval = True
    required = {
        "list": "staff_leave.view",
        "summary": "staff_leave.view",
        "create": "staff_leave.decide",
        "approve": "staff_leave.decide",
        "decline": "staff_leave.decide",
        "cancel": "staff_leave.decide",
    }
    search = ["employee__full_name", "employee__membership__user__full_name"]
    filters = {"employee": "employee__public_id", "type": "type__public_id", "status": "status"}
    sortable = {"first": "first", "asked": "created_at"}

    def states(self):
        return selectors.leave_states(self.request.academy)

    def get_queryset(self):
        return selectors.leave_requests()

    def list(self, request):
        return self.many(self.get_queryset(), s.LeaveSerializer)

    def create(self, request):
        """Leave entered by HR is approved at once."""
        data = self.valid(s.LeaveInput)
        found = leave.request_leave(actor=request.membership, approve=True, **data)
        return self.out(s.LeaveSerializer, found, 201)

    def _decide(self, approve: bool, serializer):
        note = self.valid(serializer).get("note", "")
        found = leave.decide(self.one(), actor=self.request.membership, approve=approve, note=note)
        return self.out(s.LeaveSerializer, found)

    @action(detail=True, methods=["post"])
    def approve(self, request, public_id):
        return self._decide(True, s.NoteInput)

    @action(detail=True, methods=["post"])
    def decline(self, request, public_id):
        return self._decide(False, s.WhyInput)

    @action(detail=True, methods=["post"])
    def cancel(self, request, public_id):
        note = self.valid(s.NoteInput).get("note", "")
        return self.out(
            s.LeaveSerializer, leave.cancel(self.one(), actor=request.membership, note=note)
        )


class AttendanceViewSet(HrViewSet):
    """The register of one day, ?day=, today when left out."""

    required = {"list": "staff_attendance.manage", "create": "staff_attendance.manage"}
    search = ["shown_name", "code"]
    filters = {"department": "department__public_id"}

    def list(self, request):
        day = asked_day(request, "day")
        rows = selectors.attendance_on(request.academy, day)
        response = self.many(rows, s.AttendanceSerializer)
        is_off = not leave.working_days(settings_of(request.academy), day, day)
        response.data |= {"day": day, "is_off": is_off}
        return response

    def create(self, request):
        data = self.valid(s.MarkInput)
        wanted = {r["employee"]: r["status"] for r in data["rows"]}
        found = list(
            Employee.objects.filter(public_id__in=wanted).select_related("membership__user")
        )
        if len(found) != len(wanted):
            raise NotFound
        rows = [{"employee": e, "status": wanted[e.public_id]} for e in found]
        n = leave.mark(request.academy, actor=request.membership, day=data["day"], rows=rows)
        return Response({"changed": n})


# --- expense claims --------------------------------------------------------------------------
class ClaimViewSet(SummaryMixin, HrViewSet):
    has_approval = True
    payout = "claim"
    required = {
        "list": "expense.view",
        "summary": "expense.view",
        "create": "expense.decide",
        "approve": "expense.decide",
        "decline": "expense.decide",
        "send": "expense.decide",
    }
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    search = ["employee__full_name", "employee__membership__user__full_name", "about"]
    filters = {"employee": "employee__public_id", "category": "category__public_id"}
    sortable = {"spent": "spent_on", "amount": "amount", "asked": "created_at"}

    def states(self):
        return selectors.claim_states()

    def get_queryset(self):
        return selectors.claims()

    def list(self, request):
        return self.many(self.get_queryset(), s.ClaimSerializer)

    def _again(self, claim, status=200):
        return self.out(s.ClaimSerializer, self.get_queryset().get(pk=claim.pk), status)

    def create(self, request):
        data = self.valid(s.ClaimInput)
        return self._again(expenses.claim(actor=request.membership, **data), 201)

    @action(detail=True, methods=["post"])
    def approve(self, request, public_id):
        data = self.valid(s.ApproveClaimInput)
        return self._again(expenses.approve(self.one(), actor=request.membership, **data))

    @action(detail=True, methods=["post"])
    def decline(self, request, public_id):
        data = self.valid(s.WhyInput)
        return self._again(expenses.decline(self.one(), actor=request.membership, **data))

    @action(detail=True, methods=["post"])
    def send(self, request, public_id):
        """Pay one that was to go with the next salary on its own after all."""
        return self._again(expenses.send(self.one(), actor=request.membership))


# --- payroll -----------------------------------------------------------------------------------
REGISTER = [  # the columns of the file, for the bank, PF and ESI
    ("Employee number", "code"), ("Name", "name"), ("Department", "department"),
    ("Job title", "job_title"), ("Days in month", "month_days"), ("Unpaid days", "unpaid_days"),
    ("Paid days", "paid_days"), ("Gross", "gross"), ("Deductions", "deductions"),
    ("Expense claims", "reimbursed"), ("Net pay", "net"), ("PAN", "pan"), ("UAN", "uan"),
    ("Wages", "wages"), ("PF wages", "pf_wages"), ("PF, employee", "pf_employee"),
    ("PF, employer", "pf_employer"), ("Pension wages", "eps_wages"), ("Pension (EPS)", "eps"),
    ("EDLI", "edli"), ("ESI number", "esi_number"), ("ESI, employee", "esi_employee"),
    ("ESI, employer", "esi_employer"), ("Bank", "bank_name"), ("Account number", "bank_account"),
    ("IFSC", "bank_ifsc"),
]  # fmt: skip
AS_TEXT = {"uan", "esi_number", "bank_account"}


def safe_cell(field: str, value) -> str:
    """A spreadsheet must not run what someone typed, nor round a long number."""
    text = str(value)
    if field in AS_TEXT and text:
        return f'="{text}"'  # digits only, which the model makes sure of
    return f"'{text}" if text[:1] in "=+-@\t\r" and isinstance(value, str) else text


class PayrollViewSet(HrViewSet):
    payout = "salary"
    required = {
        "list": "payroll.view",
        "retrieve": "payroll.view",
        "create": "payroll.run",
        "recalculate": "payroll.run",
        "approve": "payroll.run",
        "reopen": "payroll.run",
        "destroy": "payroll.run",
        "register": "payroll.pay",
    }

    def get_queryset(self):
        return selectors.payrolls()

    def list(self, request):
        return self.many(self.get_queryset(), s.PayrollSerializer)

    def _again(self, found, status=200):
        found = self.get_queryset().get(pk=found.pk)
        payouts.attach(self.payout, [found])
        data = s.PayrollSerializer(found, context={"membership": self.request.membership}).data
        data["totals"] = payroll.totals(found)
        data["without_salary"] = selectors.without_salary(found)
        data["to_check"] = found.payslips.exclude(warnings=[]).count()
        return Response(data, status=status)

    def retrieve(self, request, public_id):
        return self._again(self.one())

    def create(self, request):
        month = self.valid(s.MonthInput)["month"]
        found = payroll.start(request.academy, actor=request.membership, month=month)
        return self._again(found, 201)

    def destroy(self, request, public_id):
        payroll.discard(self.one(), actor=request.membership)
        return Response(status=204)

    @action(detail=True, methods=["post"])
    def recalculate(self, request, public_id):
        return self._again(payroll.recalculate(self.one()))

    @action(detail=True, methods=["post"])
    def approve(self, request, public_id):
        return self._again(payroll.approve(self.one(), actor=request.membership))

    @action(detail=True, methods=["post"])
    def reopen(self, request, public_id):
        why = self.valid(s.WhyInput)["note"]
        return self._again(payroll.reopen(self.one(), actor=request.membership, reason=why))

    @action(detail=True, methods=["get"])
    def register(self, request, public_id):
        """Everyone in one file, as its name and text. One month is never more than the staff."""
        found = self.one()
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow([head for head, _ in REGISTER])
        for slip in found.payslips.iterator(chunk_size=500):
            writer.writerow([safe_cell(f, getattr(slip, f)) for _, f in REGISTER])
        audit.record("payroll.downloaded", found, actor=request.user, academy=request.academy)
        return Response({"name": f"payroll-{found.month:%Y-%m}.csv", "text": out.getvalue()})


def to_date(slip) -> dict:
    """The financial year so far, for the foot of a payslip."""
    return selectors.year_to_date(slip, financial_year(slip.payroll.month)[0])


class PayslipViewSet(SummaryMixin, HrViewSet):
    required = {
        "list": "payroll.view",
        "summary": "payroll.view",
        "retrieve": "payroll.view",
        "add_line": "payroll.run",
        "remove_line": "payroll.run",
    }
    search = ["name", "code"]
    filters = {"payroll": "payroll__public_id", "employee": "employee__public_id"}
    sortable = {"name": "name", "net": "net", "gross": "gross", "month": "payroll__month"}

    def states(self):
        return selectors.payslip_states()

    def get_queryset(self):
        return selectors.payslips()

    def list(self, request):
        return self.many(self.get_queryset(), s.PayslipRow)

    def _full(self, slip, status=200):
        data = s.PayslipSerializer(slip).data
        return Response({**data, "to_date": to_date(slip)}, status=status)

    def retrieve(self, request, public_id):
        return self._full(self.one())

    @action(detail=True, methods=["post"], url_path="lines")
    def add_line(self, request, public_id):
        payroll.add_line(self.one(), actor=request.membership, **self.valid(s.LineInput))
        return self._full(self.one(), 201)

    @action(detail=True, methods=["delete"], url_path="lines/(?P<line_id>[0-9a-f-]{36})")
    def remove_line(self, request, public_id, line_id):
        slip = self.one()
        line = PayslipLine.objects.filter(payslip=slip, public_id=line_id).first()
        if line is None:
            raise NotFound
        payroll.remove_line(slip, line, actor=request.membership)
        return self._full(self.one())


# --- set-up ---------------------------------------------------------------------------------------
class SettingsView(APIView):
    required = {"get": PANEL, "patch": "hr.manage"}

    def get(self, request):
        return Response(s.SettingsSerializer(settings_of(request.academy)).data)

    def patch(self, request):
        """New rules are used from the next time a payroll is worked out."""
        rules = settings_of(request.academy)
        found = s.SettingsSerializer(rules, data=request.data, partial=True)
        found.is_valid(raise_exception=True)
        month = found.validated_data.get("leave_year_month", rules.leave_year_month)
        if month != rules.leave_year_month and LeaveRequest.objects.exists():
            raise BusinessError("Leave has been asked for already, so its year cannot move now.")
        before = audit.snapshot(rules, list(found.validated_data))
        found.save()
        rules.refresh_from_db()
        audit.record_update(
            "hr.settings_updated", rules, before, actor=request.user, academy=request.academy
        )
        return Response(s.SettingsSerializer(rules).data)


class SetUpViewSet(HrViewSet):
    """The short lists an academy makes for itself."""

    model = None
    serializer = None
    used = "This is in use, so it cannot be deleted. Turn it off instead."
    search = ["name"]
    filters = {"id": "public_id"}

    @property
    def required(self):
        write = dict.fromkeys(("create", "partial_update", "destroy"), "hr.manage")
        return {"list": PANEL, **write}

    def get_queryset(self):
        rows = self.model.objects.all()
        if self.request.query_params.get("active"):
            rows = rows.filter(is_active=True)
        return rows

    def list(self, request):
        return self.many(self.get_queryset(), self.serializer)

    def write(self, item):
        fields = [f for f in self.serializer.Meta.fields if f not in ("id", "people", "head_name")]
        prefix = self.model._meta.model_name
        return audit.save_and_record(item, prefix, fields, actor=self.request.user)

    @transaction.atomic
    def create(self, request):
        item = self.model(academy=request.academy, **self.valid(self.serializer))
        return self.out(self.serializer, self.write(item), 201)

    @transaction.atomic
    def partial_update(self, request, public_id):
        item = self.one()
        for key, value in self.valid(self.serializer, instance=item, partial=True).items():
            setattr(item, key, value)
        return self.out(self.serializer, self.write(item))

    def destroy(self, request, public_id):
        item = self.one()
        name = self.model._meta.model_name
        try:
            with transaction.atomic():
                audit.record(f"{name}.deleted", item, actor=request.user, academy=request.academy)
                item.delete()
        except (ProtectedError, RestrictedError):
            raise BusinessError(self.used) from None
        return Response(status=204)


class DepartmentViewSet(SetUpViewSet):
    model, serializer = Department, s.DepartmentSerializer

    def get_queryset(self):
        here = selectors.working(today(self.request.academy))
        people = Employee.objects.filter(here).order_by().values("department")
        count = people.filter(department=OuterRef("pk")).annotate(n=Count("pk")).values("n")
        return Department.objects.select_related("head__membership__user").annotate(
            people=Coalesce(Subquery(count, output_field=IntegerField()), 0)
        )

    def write(self, item):
        if item.head and not item.head.membership_id:
            raise BusinessError("The head has to be someone who signs in.")
        return super().write(item)


class ComponentViewSet(SetUpViewSet):
    model, serializer = PayComponent, s.ComponentSerializer

    def write(self, item):
        if item.pk and item.lines.exists():
            old = PayComponent.objects.get(pk=item.pk)
            if (old.kind, old.is_wage, old.goes_to) != (item.kind, item.is_wage, item.goes_to):
                raise BusinessError("Salaries use this already. You can rename it or turn it off.")
        return super().write(item)


class LeaveTypeViewSet(SetUpViewSet):
    model, serializer = LeaveType, s.LeaveTypeSerializer

    def write(self, item):
        return leave.save_type(item, actor=self.request.membership)


class HolidayViewSet(SetUpViewSet):
    model, serializer = Holiday, s.HolidaySerializer
    sortable = {"day": "day"}

    def get_queryset(self):
        rows = Holiday.objects.all()
        if self.request.query_params.get("show") == "upcoming":
            rows = rows.filter(day__gte=today(self.request.academy))
        return rows


class ExpenseCategoryViewSet(SetUpViewSet):
    model, serializer = ExpenseCategory, s.ExpenseCategorySerializer


# --- My HR -------------------------------------------------------------------------------------
class Mine:
    """Everyone may use these, but only about themselves."""

    required = dict.fromkeys(
        ("get", "list", "retrieve", "create", "cancel", "withdraw", "summary"), ANY_MEMBER
    )
    filters: dict[str, str] = {}
    search: list[str] = []

    @property
    def me(self) -> Employee:
        if not hasattr(self, "_me"):
            self._me = selectors.own_employee(self.request.membership)
        if self._me is None:
            raise NotFound
        return self._me


class MyOverviewView(Mine, APIView):
    def get(self, request):
        me = self.me
        found = selectors.employees().get(pk=me.pk)
        ahead = Holiday.objects.filter(day__gte=today(request.academy))[:5]
        context = {"membership": request.membership}
        slip = selectors.given_out(me).first()
        rules, now = settings_of(request.academy), today(request.academy)
        mine = Attendance.objects.filter(employee=me, day=now).first()
        return Response(
            {
                "today": now,
                "check_in": {
                    "is_on": rules.check_in_on,
                    "asks_place": rules.check_in_place,
                    "in_at": mine and mine.in_at,
                    "out_at": mine and mine.out_at,
                },
                "shift": me.shift and f.ShiftSerializer(me.shift).data,
                "to_approve": approvals.waiting_for(request.membership).count(),
                "celebrations": selectors.celebrations(request.academy)
                if rules.show_birthdays
                else [],
                "employee": s.EmployeeSerializer(found).data,
                "private": s.PrivateSerializer(me).data,
                "balances": leave_left(me),
                "holidays": s.HolidaySerializer(ahead, many=True).data,
                "payslip": slip and s.OwnPayslipRow(slip, context=context).data,
            }
        )


class MyLeaveViewSet(Mine, LeaveViewSet):
    required = Mine.required
    filters = {"status": "status"}
    search = []
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        return super().get_queryset().filter(employee=self.me)

    def create(self, request):
        data = self.valid(s.MyLeaveInput)
        found = leave.request_leave(self.me, actor=request.membership, **data)
        return self.out(s.LeaveSerializer, found, 201)


class MyClaimViewSet(Mine, ClaimViewSet):
    required = Mine.required
    filters = {}
    search = []

    def get_queryset(self):
        return super().get_queryset().filter(employee=self.me)

    def create(self, request):
        data = self.valid(s.MyClaimInput)
        return self._again(expenses.claim(self.me, actor=request.membership, **data), 201)

    @action(detail=True, methods=["post"])
    def withdraw(self, request, public_id):
        return self._again(expenses.withdraw(self.one(), actor=request.membership))


class MyPayslipViewSet(Mine, HrViewSet):
    required = Mine.required

    def get_queryset(self):
        return selectors.given_out(self.me)

    def list(self, request):
        return self.many(self.get_queryset(), s.OwnPayslipRow)

    def retrieve(self, request, public_id):
        slip = self.one()
        return Response({**s.OwnPayslipSerializer(slip).data, "to_date": to_date(slip)})


class MyDocumentViewSet(Mine, HrViewSet):
    required = Mine.required

    def get_queryset(self):
        return selectors.documents().filter(employee=self.me)

    def list(self, request):
        return self.many(self.get_queryset(), s.DocumentSerializer)


class MyLeaveTypeViewSet(Mine, HrViewSet):
    required = Mine.required
    search = ["name"]

    def list(self, request):
        self.me  # noqa: B018 - only for employees
        return self.many(LeaveType.objects.filter(is_active=True), s.LeaveTypeSerializer)


class MyExpenseCategoryViewSet(Mine, HrViewSet):
    required = Mine.required
    search = ["name"]

    def list(self, request):
        self.me  # noqa: B018 - only for employees
        rows = ExpenseCategory.objects.filter(is_active=True)
        return self.many(rows, s.ExpenseCategorySerializer)
