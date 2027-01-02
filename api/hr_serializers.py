from datetime import date
from decimal import Decimal

from rest_framework import serializers

from api.serializers import IdMixin, TenantField
from courses import files
from hr.models import (
    Attendance,
    Department,
    Employee,
    EmployeeDocument,
    ExpenseCategory,
    ExpenseClaim,
    ExpenseReceipt,
    Holiday,
    HrSettings,
    LeaveRequest,
    LeaveType,
    PayComponent,
    PayMethod,
    Payroll,
    Payslip,
    PayslipLine,
    Salary,
    SalaryLine,
    Shift,
)
from hr.people import PRIVATE
from ledger import payouts
from rbac.models import Role
from rbac.selectors import role_permissions

CENT = Decimal("0.01")


def amount(**kwargs) -> serializers.DecimalField:
    return serializers.DecimalField(
        max_digits=12, decimal_places=2, **{"min_value": Decimal(0), **kwargs}
    )


def reason(**kwargs) -> serializers.CharField:
    return serializers.CharField(
        max_length=300, **{"required": False, "allow_blank": True, **kwargs}
    )


class TrailField(serializers.SerializerMethodField):
    """The approval of a request, when `hr.approvals.attach` put it there."""

    def to_representation(self, obj) -> dict | None:
        from api.hr_flow_serializers import TrailSerializer

        found = getattr(obj, "approval", None)
        return TrailSerializer(found, context=self.context).data if found else None


def payout_of(obj, member) -> dict | None:
    """Where the payment of an HR record is in Accounts, when `ledger.payouts.attach` put it on."""
    found = getattr(obj, "payout", None)
    if found is None:
        return None
    steps = found.approval.tasks.all() if found.approval else []
    may_ask = payouts.ASKS[found.kind] in role_permissions(member.role)
    return {
        "id": str(found.public_id),
        "status": found.status,
        "status_label": found.get_status_display(),
        "amount": str(found.amount),
        "note": found.decision_note,
        "waiting_for": next((t.label for t in steps if t.status == "waiting"), ""),
        "paid_on": found.paid_on,
        "can_ask_again": may_ask and found.status == "declined",
        "can_take_back": may_ask
        and found.status == "waiting"
        and found.kind in payouts.CAN_TAKE_BACK,
    }


class PayoutField(serializers.SerializerMethodField):
    def to_representation(self, obj) -> dict | None:
        return payout_of(obj, self.context["membership"])


# --- employees -------------------------------------------------------------------------
class EmployeeSerializer(IdMixin, serializers.ModelSerializer):
    """What anyone who may see employees sees. Needs `hr.selectors.employees`."""

    name = serializers.CharField(source="shown_name")
    email = serializers.CharField(source="shown_email")
    phone = serializers.CharField(source="shown_phone")
    department_id = serializers.UUIDField(source="department.public_id", default=None)
    department = serializers.CharField(source="department.name", default="")
    manager_id = serializers.UUIDField(source="manager.public_id", default=None)
    manager = serializers.CharField(source="manager.name", default="")
    shift_id = serializers.UUIDField(source="shift.public_id", default=None)
    shift = serializers.CharField(source="shift.name", default="")
    type_label = serializers.CharField(source="get_type_display")
    exit_label = serializers.CharField(source="get_exit_reason_display")
    # Their sign-in, for `/staff/` and `/trainers/`. Empty for those who have none.
    account = serializers.SerializerMethodField()

    class Meta:
        model = Employee
        fields = [
            "id", "code", "name", "email", "phone", "department_id", "department", "job_title",
            "type", "type_label", "manager_id", "manager", "shift_id", "shift", "joined_on",
            "probation_ends_on", "confirmed_on", "contract_ends_on", "left_on",
            "exit_reason", "exit_label", "exit_note", "account",
        ]  # fmt: skip
        read_only_fields = fields

    def get_account(self, obj) -> dict | None:
        m = obj.membership
        if m is None:
            return None
        return {
            "id": str(m.public_id), "status": m.status, "role": m.role.name,
            "role_id": str(m.role.public_id),
            "kind": "trainer" if m.role.base_type == Role.BaseType.TRAINER else "staff",
        }  # fmt: skip


class EmployeeInput(serializers.ModelSerializer):
    full_name = serializers.CharField(max_length=150)
    department = TenantField(Department, required=False, allow_null=True)
    manager = TenantField(Employee, required=False, allow_null=True)
    shift = TenantField(Shift, required=False, allow_null=True)

    class Meta:
        model = Employee
        fields = [
            "full_name", "email", "phone", "code", "department", "job_title", "type", "manager",
            "shift", "joined_on", "probation_ends_on", "contract_ends_on",
        ]  # fmt: skip
        extra_kwargs = {"code": {"required": False, "allow_blank": True}}
        validators = []

    def validate_code(self, value: str) -> str:
        if self.partial and not value:
            raise serializers.ValidationError("Enter an employee number.")
        return value


class NewEmployeeInput(EmployeeInput):
    """With a role they can also sign in."""

    role = TenantField(Role, required=False, allow_null=True)

    class Meta(EmployeeInput.Meta):
        fields = [*EmployeeInput.Meta.fields, "role"]


class AccessInput(serializers.Serializer):
    role = TenantField(Role)
    email = serializers.EmailField()


class PrivateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Employee
        fields = PRIVATE

    def to_internal_value(self, data):
        data = {k: v for k, v in data.items()}
        for name in ("pan", "bank_ifsc"):
            if isinstance(data.get(name), str):
                data[name] = data[name].strip().upper()
        for name in ("bank_account", "uan", "esi_number"):
            if isinstance(data.get(name), str):
                data[name] = data[name].replace(" ", "")
        return super().to_internal_value(data)


class ExitInput(serializers.Serializer):
    left_on = serializers.DateField()
    exit_reason = serializers.ChoiceField(Employee.ExitReason.choices)
    exit_note = reason()
    suspend = serializers.BooleanField(default=False)


class DocumentSerializer(IdMixin, serializers.ModelSerializer):
    employee = serializers.CharField(source="employee.name")
    employee_id = serializers.UUIDField(source="employee.public_id")
    kind_label = serializers.CharField(source="get_kind_display")
    added_by = serializers.CharField(source="added_by.full_name", default="")
    link = serializers.SerializerMethodField()

    class Meta:
        model = EmployeeDocument
        fields = [
            "id", "employee", "employee_id", "kind", "kind_label", "title", "file_name", "size",
            "expires_on", "added_by", "created_at", "link",
        ]  # fmt: skip

    def get_link(self, obj) -> str:
        return files.link_for(obj, self.context["membership"])


class DocumentInput(serializers.Serializer):
    employee = TenantField(Employee)
    kind = serializers.ChoiceField(EmployeeDocument.Kind.choices)
    title = serializers.CharField(max_length=120, required=False, allow_blank=True)
    expires_on = serializers.DateField(required=False, allow_null=True)
    file = serializers.FileField()


# --- salary -----------------------------------------------------------------------------
class SalaryLineSerializer(serializers.ModelSerializer):
    component = serializers.UUIDField(source="component.public_id")
    name = serializers.CharField(source="component.name")
    kind = serializers.CharField(source="component.kind")
    is_wage = serializers.BooleanField(source="component.is_wage")

    class Meta:
        model = SalaryLine
        fields = ["component", "name", "kind", "is_wage", "amount"]


class SalarySerializer(IdMixin, serializers.ModelSerializer):
    lines = SalaryLineSerializer(many=True)
    gross = serializers.SerializerMethodField()
    by = serializers.CharField(source="by_user.full_name", default="")

    class Meta:
        model = Salary
        fields = ["id", "starts_on", "note", "by", "created_at", "lines", "gross"]

    def get_gross(self, obj) -> str:
        lines = [x.amount for x in obj.lines.all() if x.component.kind == "earning"]
        return str(sum(lines, Decimal(0)))


class SalaryLineInput(serializers.Serializer):
    component = TenantField(PayComponent)
    amount = amount()


class SalaryInput(serializers.Serializer):
    starts_on = serializers.DateField()
    # A raise that counts from an earlier month: the difference is added as arrears.
    counts_from = serializers.DateField(required=False, allow_null=True)
    note = serializers.CharField(max_length=200, required=False, allow_blank=True)
    lines = SalaryLineInput(many=True, allow_empty=False, max_length=40)


# --- leave and attendance ------------------------------------------------------------------
class BalanceSerializer(serializers.Serializer):
    id = serializers.UUIDField(source="type.public_id")
    name = serializers.CharField(source="type.name")
    year = serializers.IntegerField()
    granted = serializers.FloatField()
    carried = serializers.FloatField()
    adjusted = serializers.FloatField()
    taken = serializers.FloatField()
    waiting = serializers.FloatField()
    left = serializers.FloatField()
    note = serializers.CharField()


class AdjustInput(serializers.Serializer):
    type = TenantField(LeaveType)
    year = serializers.IntegerField(min_value=2000, max_value=2100, required=False)
    days = serializers.DecimalField(max_digits=4, decimal_places=1)
    note = serializers.CharField(max_length=200)

    def validate_days(self, value: Decimal) -> Decimal:
        if not value or value % Decimal("0.5"):
            raise serializers.ValidationError("Enter days or half days, such as 2 or -1.5.")
        return value


class LeaveSerializer(IdMixin, serializers.ModelSerializer):
    employee = serializers.CharField(source="employee.name")
    employee_id = serializers.UUIDField(source="employee.public_id")
    type = serializers.CharField(source="type.name")
    is_paid = serializers.BooleanField(source="type.is_paid")
    days = serializers.FloatField()
    decided_by = serializers.CharField(source="decided_by.full_name", default="")
    approval = TrailField()

    class Meta:
        model = LeaveRequest
        fields = [
            "id", "employee", "employee_id", "type", "is_paid", "first", "last", "half_day",
            "days", "reason", "status", "decided_by", "decided_at", "decision_note", "created_at",
            "approval",
        ]  # fmt: skip


class MyLeaveInput(serializers.Serializer):
    type = TenantField(LeaveType)
    first = serializers.DateField()
    last = serializers.DateField()
    half_day = serializers.BooleanField(default=False)
    reason = reason()


class LeaveInput(MyLeaveInput):
    employee = TenantField(Employee)


class NoteInput(serializers.Serializer):
    note = reason()


class WhyInput(serializers.Serializer):
    note = reason(required=True, allow_blank=False)


class AttendanceSerializer(IdMixin, serializers.ModelSerializer):
    name = serializers.CharField(source="shown_name")
    department = serializers.CharField(source="department.name", default="")
    status = serializers.CharField(source="marked", default="", allow_null=True)
    on_leave = serializers.CharField(allow_null=True)
    on_half_leave = serializers.BooleanField(allow_null=True)
    shift = serializers.CharField(source="shift.name", default="")
    in_at = serializers.DateTimeField()
    out_at = serializers.DateTimeField()
    late = serializers.IntegerField()
    early = serializers.IntegerField()
    in_place = serializers.CharField()
    out_place = serializers.CharField()

    class Meta:
        model = Employee
        fields = [
            "id", "code", "name", "department", "status", "on_leave", "on_half_leave", "shift",
            "in_at", "out_at", "late", "early", "in_place", "out_place",
        ]  # fmt: skip


class MarkRow(serializers.Serializer):
    employee = serializers.UUIDField()
    status = serializers.ChoiceField(Attendance.Status.choices, allow_blank=True)


class MarkInput(serializers.Serializer):
    day = serializers.DateField()
    rows = MarkRow(many=True, allow_empty=False, max_length=100)


# --- expenses -------------------------------------------------------------------------------
class ReceiptSerializer(IdMixin, serializers.ModelSerializer):
    link = serializers.SerializerMethodField()

    class Meta:
        model = ExpenseReceipt
        fields = ["id", "file_name", "size", "link"]

    def get_link(self, obj) -> str:
        return files.link_for(obj, self.context["membership"])


class ClaimSerializer(IdMixin, serializers.ModelSerializer):
    employee = serializers.CharField(source="employee.name")
    employee_id = serializers.UUIDField(source="employee.public_id")
    category = serializers.CharField(source="category.name")
    status_label = serializers.CharField(source="get_status_display")
    decided_by = serializers.CharField(source="decided_by.full_name", default="")
    payroll_month = serializers.DateField(source="payslip.payroll.month", default=None)
    receipts = ReceiptSerializer(many=True)
    approval = TrailField()
    payout = PayoutField()

    class Meta:
        model = ExpenseClaim
        fields = [
            "id", "employee", "employee_id", "category", "spent_on", "amount", "approved_amount",
            "about", "status", "status_label", "decided_by", "decided_at", "decision_note",
            "with_salary", "payroll_month", "paid_on", "method", "reference", "receipts",
            "created_at", "approval", "payout",
        ]  # fmt: skip


class MyClaimInput(serializers.Serializer):
    category = TenantField(ExpenseCategory)
    spent_on = serializers.DateField()
    amount = amount(min_value=CENT)
    about = serializers.CharField(max_length=300)
    receipts = serializers.ListField(
        child=serializers.FileField(), required=False, max_length=files.MAX_WORK_FILES
    )


class ClaimInput(MyClaimInput):
    employee = TenantField(Employee)


class ApproveClaimInput(NoteInput):
    amount = amount(min_value=CENT, required=False)
    with_salary = serializers.BooleanField(default=False)


class PaidInput(serializers.Serializer):
    paid_on = serializers.DateField()
    method = serializers.ChoiceField(PayMethod.choices)
    reference = serializers.CharField(max_length=120, required=False, allow_blank=True)


# --- payroll ---------------------------------------------------------------------------------
class PayrollSerializer(IdMixin, serializers.ModelSerializer):
    people = serializers.IntegerField()
    net = serializers.DecimalField(max_digits=14, decimal_places=2, allow_null=True)
    approved_by = serializers.CharField(source="approved_by.full_name", default="")
    method_label = serializers.CharField(source="get_method_display")
    payout = PayoutField()

    class Meta:
        model = Payroll
        fields = [
            "id", "month", "status", "people", "net", "approved_by", "approved_at", "paid_on",
            "method_label", "reference", "updated_at", "payout",
        ]  # fmt: skip


class MonthInput(serializers.Serializer):
    month = serializers.DateField()

    def validate_month(self, value: date) -> date:
        return value.replace(day=1)


class PayslipRow(IdMixin, serializers.ModelSerializer):
    month = serializers.DateField(source="payroll.month")
    status = serializers.CharField(source="payroll.status")
    employee_id = serializers.UUIDField(source="employee.public_id")
    unpaid_days = serializers.FloatField()
    paid_days = serializers.FloatField()

    class Meta:
        model = Payslip
        fields = [
            "id", "month", "status", "employee_id", "name", "code", "job_title", "department",
            "month_days", "unpaid_days", "paid_days", "gross", "deductions", "reimbursed", "net",
            "wages", "pf_wages", "pf_employee", "pf_employer", "eps_wages", "eps", "edli",
            "esi_employee", "esi_employer", "uan", "esi_number", "warnings",
        ]  # fmt: skip


class OwnPayslipRow(PayslipRow):
    """Without the notes meant for HR."""

    class Meta(PayslipRow.Meta):
        fields = [f for f in PayslipRow.Meta.fields if f != "warnings"]


class PayslipLineSerializer(IdMixin, serializers.ModelSerializer):
    class Meta:
        model = PayslipLine
        fields = ["id", "kind", "name", "amount", "by_hand"]


class PayslipSerializer(PayslipRow):
    lines = PayslipLineSerializer(many=True)
    paid_on = serializers.DateField(source="payroll.paid_on")
    method_label = serializers.CharField(source="payroll.get_method_display")

    class Meta(PayslipRow.Meta):
        fields = [
            *PayslipRow.Meta.fields, "pan", "bank_name", "bank_account", "bank_ifsc", "lines",
            "paid_on", "method_label",
        ]  # fmt: skip


class OwnPayslipSerializer(PayslipSerializer):
    class Meta(PayslipSerializer.Meta):
        fields = [f for f in PayslipSerializer.Meta.fields if f != "warnings"]


class LineInput(serializers.Serializer):
    kind = serializers.ChoiceField(["earning", "deduction"])
    name = serializers.CharField(max_length=60)
    amount = amount(min_value=CENT)
    goes_to = serializers.ChoiceField(PayComponent.Goes.choices, default="", allow_blank=True)


class GratuitySerializer(serializers.Serializer):
    """Made from an employee and what `hr.pay.gratuity` found."""

    def to_representation(self, pair) -> dict:
        e, due = pair
        paid = getattr(e, "gratuity", None)
        return {
            "id": str(e.public_id),
            "name": e.name,
            "code": e.code,
            "type_label": e.get_type_display(),
            "joined_on": e.joined_on,
            "left_on": e.left_on,
            "payout": payout_of(e, self.context["membership"]),
            "wages": str(due.wages),
            "years": str(due.years),
            "amount": str(due.amount),
            "is_due": due.is_due,
            "due_from": due.due_from,
            "paid": paid
            and {
                "amount": str(paid.amount), "paid_on": paid.paid_on, "note": paid.note,
                "method_label": paid.get_method_display(), "reference": paid.reference,
                "wages": str(paid.wages), "years": str(paid.years),
            },
        }  # fmt: skip


class GratuityInput(serializers.Serializer):
    amount = amount(min_value=CENT)
    note = reason()


# --- set-up -----------------------------------------------------------------------------------
class SettingsSerializer(serializers.ModelSerializer):
    week_off = serializers.ListField(
        child=serializers.IntegerField(min_value=0, max_value=6), max_length=6
    )

    class Meta:
        model = HrSettings
        exclude = ["id", "public_id", "academy", "created_at", "updated_at", "next_code", "told_on"]

    def validate_week_off(self, value: list[int]) -> list[int]:
        return sorted(set(value))


class DepartmentSerializer(IdMixin, serializers.ModelSerializer):
    people = serializers.IntegerField(read_only=True, default=0)
    head = TenantField(Employee, required=False, allow_null=True)
    head_name = serializers.CharField(source="head.name", read_only=True, default="")

    class Meta:
        model = Department
        fields = ["id", "name", "head", "head_name", "people"]


class ComponentSerializer(IdMixin, serializers.ModelSerializer):
    class Meta:
        model = PayComponent
        fields = ["id", "name", "kind", "is_wage", "goes_to", "is_active", "order"]

    def validate(self, data):
        kind = data.get("kind", self.instance and self.instance.kind)
        if kind == PayComponent.Kind.EARNING:
            data["goes_to"] = ""
        else:
            data["is_wage"] = False
        return data


class LeaveTypeSerializer(IdMixin, serializers.ModelSerializer):
    days_a_year = serializers.DecimalField(5, 1, min_value=0, max_value=366, default=0)
    carry_most = serializers.DecimalField(5, 1, min_value=0, max_value=366, default=0)

    class Meta:
        model = LeaveType
        fields = ["id", "name", "is_paid", "days_a_year", "carry_most", "pays_out", "is_active"]


class HolidaySerializer(IdMixin, serializers.ModelSerializer):
    class Meta:
        model = Holiday
        fields = ["id", "day", "name"]


class ExpenseCategorySerializer(IdMixin, serializers.ModelSerializer):
    class Meta:
        model = ExpenseCategory
        fields = ["id", "name", "most", "is_active"]
