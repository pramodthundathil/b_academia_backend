"""Approvals, requests, loans, letters, and the life of an employee."""

import re

from rest_framework import serializers

from api.hr_serializers import (
    CENT,
    PaidInput,
    PayoutField,
    PrivateSerializer,
    ReceiptSerializer,
    TrailField,
    amount,
    reason,
)
from api.serializers import IdMixin, RichTextField, TenantField
from hr import approvals, requests
from hr.letters import WORDS
from hr.models import (
    BOOK_KINDS,
    ApprovalTask,
    Approver,
    Attendance,
    Employee,
    EmployeeTask,
    JobChange,
    Letter,
    LetterTemplate,
    Loan,
    PayExtra,
    Repayment,
    RequestKind,
    Shift,
    StaffRequest,
    TaskTemplate,
    When,
)
from rbac.models import Role
from rbac.selectors import role_permissions


# --- approvals ---------------------------
class StepSerializer(serializers.Serializer):
    label = serializers.CharField()
    status = serializers.CharField()
    by = serializers.CharField(source="by_user.full_name", default="")
    acted_at = serializers.DateTimeField()
    note = serializers.CharField()


class TrailSerializer(serializers.Serializer):
    """Who has to agree to a request and who has. `context["membership"]` is the reader."""

    def to_representation(self, approval) -> dict:
        me = self.context["membership"]
        tasks = list(approval.tasks.all())
        now = next((t for t in tasks if t.status == "waiting"), None)
        is_own = approval.employee.membership_id == me.pk
        return {
            "id": str(approval.public_id),
            "steps": StepSerializer(tasks, many=True).data,
            "waiting_for": now.label if now else "",
            "is_own": is_own,
            # For oneself it is refused later, unless nobody else could decide.
            "can_act": bool(now) and not is_own and approvals.may_act(now, approval, me),
        }


class RuleStepSerializer(serializers.Serializer):
    who = serializers.ChoiceField(Approver.choices)
    role = TenantField(Role, required=False, allow_null=True)
    person = TenantField(Employee, required=False, allow_null=True)
    above = amount(required=False, allow_null=True)

    def validate(self, data):
        for who in ("role", "person"):
            if data["who"] == who and not data.get(who):
                raise serializers.ValidationError({who: "Choose one."})
        return data

    def to_representation(self, step) -> dict:
        return {
            **super().to_representation(step),
            "role_name": step.role.name if step.role else "",
            "person_name": step.person.name if step.person else "",
        }


class RuleInput(serializers.Serializer):
    kind = serializers.ChoiceField(RequestKind.choices)
    steps = RuleStepSerializer(many=True, max_length=6)


class InboxSerializer(IdMixin, serializers.ModelSerializer):
    """One step that waits for the reader, or that they decided."""

    kind = serializers.CharField(source="approval.kind")
    kind_label = serializers.CharField(source="approval.get_kind_display")
    employee = serializers.CharField(source="approval.employee.name")
    summary = serializers.CharField(source="approval.summary")
    result = serializers.CharField(source="approval.status")
    asked_at = serializers.DateTimeField(source="approval.created_at")
    approval = TrailSerializer()

    class Meta:
        model = ApprovalTask
        fields = [
            "id", "kind", "kind_label", "employee", "summary", "status", "result", "asked_at",
            "acted_at", "note", "approval",
        ]  # fmt: skip


class DecideInput(serializers.Serializer):
    note = reason()
    amount = amount(min_value=CENT, required=False, allow_null=True)
    with_salary = serializers.BooleanField(required=False, allow_null=True, default=None)
    months = serializers.IntegerField(min_value=1, max_value=60, required=False, allow_null=True)
    day = serializers.DateField(required=False, allow_null=True)


class RequestSerializer(IdMixin, serializers.ModelSerializer):
    employee = serializers.CharField(source="employee.name")
    employee_id = serializers.UUIDField(source="employee.public_id")
    kind_label = serializers.CharField(source="get_kind_display")
    decided_by = serializers.CharField(source="decided_by.full_name", default="")
    summary = serializers.SerializerMethodField()
    data = serializers.SerializerMethodField()
    approval = TrailField()

    class Meta:
        model = StaffRequest
        fields = [
            "id", "employee", "employee_id", "kind", "kind_label", "status", "summary", "day",
            "amount", "months", "hours", "data", "reason", "decided_by", "decided_at",
            "decision_note", "created_at", "approval",
        ]  # fmt: skip

    def get_summary(self, obj) -> str:
        return requests.summary(obj, with_reason=False)

    def get_data(self, obj) -> dict:
        """New private details are only for the person, HR who may see them, and who is asked."""
        if obj.kind != RequestKind.PROFILE:
            return obj.data
        me = self.context["membership"]
        is_own = obj.employee.membership_id == me.pk
        allowed = is_own or "employee.view_private" in role_permissions(me.role)
        if not allowed and not self.context.get("is_asked"):
            return {"changes": dict.fromkeys(obj.data["changes"], "")}
        return obj.data


class AboutSerializer(serializers.Serializer):
    """What `hr.inbox.about` found, for the person who decides."""

    def to_representation(self, found) -> dict:
        context = {**self.context, "is_asked": True}
        if "voucher" in found:
            from api.accounts_serializers import VoucherSerializer

            return {"voucher": VoucherSerializer(found["voucher"], context=context).data}
        if "bill" in found:
            from api.accounts_serializers import BillSerializer

            return {"bill": BillSerializer(found["bill"], context=context).data}
        if "receipts" in found:
            files = ReceiptSerializer(found["receipts"], many=True, context=context).data
            found = {**found, "receipts": files}
        if "request" in found:
            found = {**found, "request": RequestSerializer(found["request"], context=context).data}
        return found


class RequestInput(serializers.Serializer):
    kind = serializers.ChoiceField(
        [c for c in RequestKind.choices if c[0] not in ("leave", "expense", *BOOK_KINDS)]
    )
    day = serializers.DateField(required=False, allow_null=True)
    amount = amount(min_value=CENT, required=False, allow_null=True)
    months = serializers.IntegerField(min_value=1, max_value=60, required=False, allow_null=True)
    hours = serializers.DecimalField(
        4, 2, min_value=CENT, max_value=16, required=False, allow_null=True
    )
    status = serializers.ChoiceField(Attendance.Status.choices, required=False)
    in_time = serializers.TimeField(required=False, allow_null=True)
    out_time = serializers.TimeField(required=False, allow_null=True)
    changes = serializers.DictField(required=False)
    topic = serializers.CharField(max_length=80, required=False, allow_blank=True)
    reason = serializers.CharField(max_length=500, required=False, allow_blank=True)

    def validate(self, data):
        kind = data["kind"]
        if gone := requests.missing(kind, data):
            raise serializers.ValidationError(dict.fromkeys(gone, "Fill this in."))
        allowed = {*requests.NEEDS[kind], "kind", "reason"}
        if kind == RequestKind.ATTENDANCE:
            allowed |= {"in_time", "out_time"}
        data = {k: v for k, v in data.items() if k in allowed and v is not None}
        if kind == RequestKind.PROFILE:
            unknown = set(data["changes"]) - set(requests.CHANGEABLE)
            if unknown:
                raise serializers.ValidationError({"changes": "These cannot be changed here."})
            found = PrivateSerializer(data=data["changes"], partial=True)
            found.is_valid(raise_exception=True)
            # Kept as text until it is approved, and read again then.
            data["changes"] = {
                k: v.isoformat() if hasattr(v, "isoformat") else v
                for k, v in found.validated_data.items()
            }
        return data


# --- loans and extra pay ---------------------------
class LoanSerializer(IdMixin, serializers.ModelSerializer):
    employee = serializers.CharField(source="employee.name")
    employee_id = serializers.UUIDField(source="employee.public_id")
    left = serializers.DecimalField(12, 2)
    method_label = serializers.CharField(source="get_method_display")
    payout = PayoutField()

    class Meta:
        model = Loan
        fields = [
            "id", "employee", "employee_id", "amount", "instalment", "starts_on", "repaid", "left",
            "note", "paid_on", "method_label", "reference", "created_at", "payout",
        ]  # fmt: skip


class RepaymentSerializer(IdMixin, serializers.ModelSerializer):
    how = serializers.SerializerMethodField()

    class Meta:
        model = Repayment
        fields = ["id", "day", "amount", "how", "reference"]

    def get_how(self, obj) -> str:
        if obj.payroll:
            return f"From the salary of {obj.payroll.month:%B %Y}"
        return "Final settlement" if obj.settlement_id else obj.get_method_display()


class LoanInput(serializers.Serializer):
    employee = TenantField(Employee)
    amount = amount(min_value=CENT)
    months = serializers.IntegerField(min_value=1, max_value=60)
    starts_on = serializers.DateField()
    note = reason()


class LoanChangeInput(serializers.Serializer):
    instalment = amount(min_value=CENT)
    starts_on = serializers.DateField()


class PayBackInput(PaidInput):
    amount = amount(min_value=CENT)


class ExtraSerializer(IdMixin, serializers.ModelSerializer):
    employee = serializers.CharField(source="employee.name")
    employee_id = serializers.UUIDField(source="employee.public_id")
    by = serializers.CharField(source="by_user.full_name", default="")

    class Meta:
        model = PayExtra
        fields = ["id", "employee", "employee_id", "month", "kind", "name", "amount", "by"]


class ExtraInput(serializers.Serializer):
    employees = serializers.ListField(
        child=serializers.UUIDField(), allow_empty=False, max_length=200
    )
    month = serializers.DateField()
    kind = serializers.ChoiceField(["earning", "deduction"])
    name = serializers.CharField(max_length=60)
    amount = amount(min_value=CENT)


# --- leaving ---------------------------
class LeaverSerializer(IdMixin, serializers.ModelSerializer):
    name = serializers.CharField(source="shown_name")
    exit_label = serializers.CharField(source="get_exit_reason_display")
    tasks_left = serializers.IntegerField()
    settlement = serializers.SerializerMethodField()
    payout = PayoutField()

    class Meta:
        model = Employee
        fields = [
            "id", "name", "code", "left_on", "exit_label", "tasks_left", "settlement", "payout",
        ]  # fmt: skip

    def get_settlement(self, obj) -> str:
        found = getattr(obj, "settlement", None)
        return "" if found is None else "paid" if found.paid_on else "open"


class SettlementLineInput(serializers.Serializer):
    kind = serializers.ChoiceField(["earning", "deduction"])
    name = serializers.CharField(max_length=80)
    amount = amount(min_value=CENT)


class SettlementPaidInput(PaidInput):
    note = reason()


# --- lists, history and letters ---------------------------
class TaskSerializer(IdMixin, serializers.ModelSerializer):
    employee = serializers.CharField(source="employee.name")
    employee_id = serializers.UUIDField(source="employee.public_id")
    done_by = serializers.CharField(source="done_by.full_name", default="")

    class Meta:
        model = EmployeeTask
        fields = ["id", "employee", "employee_id", "when", "name", "done_at", "done_by"]


class TaskInput(serializers.Serializer):
    employee = TenantField(Employee)
    when = serializers.ChoiceField(When.choices)
    name = serializers.CharField(max_length=120)


class TaskTemplateSerializer(IdMixin, serializers.ModelSerializer):
    class Meta:
        model = TaskTemplate
        fields = ["id", "when", "name", "order"]


class ChangeSerializer(IdMixin, serializers.ModelSerializer):
    by = serializers.CharField(source="by_user.full_name", default="")

    class Meta:
        model = JobChange
        fields = ["id", "day", "what", "old", "new", "by"]


class LetterTemplateSerializer(IdMixin, serializers.ModelSerializer):
    body = RichTextField(required=True, allow_blank=False)

    class Meta:
        model = LetterTemplate
        fields = ["id", "name", "body"]

    def validate_body(self, value: str) -> str:
        unknown = [w for w in re.findall(r"\{(\w+)\}", value) if w not in WORDS]
        if unknown:
            raise serializers.ValidationError(f"There is no {{{unknown[0]}}}.")
        return value


class LetterRow(IdMixin, serializers.ModelSerializer):
    employee = serializers.CharField(source="employee.name")
    by = serializers.CharField(source="by_user.full_name", default="")

    class Meta:
        model = Letter
        fields = ["id", "number", "title", "employee", "day", "by"]


class LetterSerializer(LetterRow):
    class Meta(LetterRow.Meta):
        fields = [*LetterRow.Meta.fields, "body"]


class FillInput(serializers.Serializer):
    employee = TenantField(Employee)
    template = TenantField(LetterTemplate)


class LetterInput(serializers.Serializer):
    employee = TenantField(Employee)
    title = serializers.CharField(max_length=80)
    body = RichTextField(required=True, allow_blank=False)
    day = serializers.DateField()


class ShiftSerializer(IdMixin, serializers.ModelSerializer):
    grace = serializers.IntegerField(min_value=0, max_value=240, default=10)

    class Meta:
        model = Shift
        fields = ["id", "name", "starts", "ends", "grace", "is_flexible", "is_active"]


class PlaceInput(serializers.Serializer):
    place = serializers.RegexField(
        r"^-?\d{1,2}(\.\d+)?,-?\d{1,3}(\.\d+)?$", max_length=40, required=False, allow_blank=True
    )


class DayInput(serializers.Serializer):
    day = serializers.DateField()
