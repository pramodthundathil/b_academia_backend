from rest_framework import serializers

from api.serializers import IdMixin, TenantField
from courses.models import Course
from crm.models import (
    Activity,
    CallStatus,
    FollowUp,
    Integration,
    Lead,
    Source,
    Stage,
    WhatsAppAccount,
    WhatsAppMessage,
    WhatsAppTemplate,
)
from crm.performance import percent
from crm.services import MAX_NOTE, key_of
from crm.whatsapp import callback_url, open_until
from rbac.models import Membership


class StageSerializer(IdMixin, serializers.ModelSerializer):
    leads = serializers.IntegerField(source="lead_count", read_only=True, default=0)

    class Meta:
        model = Stage
        fields = ["id", "name", "kind", "leads"]
        read_only_fields = ["kind"]


class AgentSerializer(IdMixin, serializers.ModelSerializer):
    name = serializers.CharField(source="user.full_name")
    role = serializers.CharField(source="role.name")

    class Meta:
        model = Membership
        fields = ["id", "name", "role"]
        read_only_fields = fields


class PerformanceSerializer(AgentSerializer):
    """One line of the leaderboard."""

    rank = serializers.IntegerField()
    calls = serializers.IntegerField()
    connected = serializers.IntegerField()
    follow_ups = serializers.IntegerField()
    joined = serializers.IntegerField()
    lost = serializers.IntegerField()
    conversion = serializers.SerializerMethodField()

    class Meta(AgentSerializer.Meta):
        fields = [
            *AgentSerializer.Meta.fields, "rank", "calls", "connected", "follow_ups", "joined",
            "lost", "conversion",
        ]  # fmt: skip
        read_only_fields = fields

    def get_conversion(self, obj) -> int | None:
        return percent(obj.joined, obj.joined + obj.lost)


class LeadSerializer(IdMixin, serializers.ModelSerializer):
    stage = serializers.CharField(source="stage.name")
    stage_id = serializers.UUIDField(source="stage.public_id")
    stage_kind = serializers.CharField(source="stage.kind")
    course = serializers.CharField(source="course.title", default="")
    course_id = serializers.UUIDField(source="course.public_id", default=None)
    assigned_to = serializers.CharField(source="assigned_to.user.full_name", default="")
    assigned_to_id = serializers.UUIDField(source="assigned_to.public_id", default=None)
    student_id = serializers.UUIDField(source="student.public_id", default=None)
    whatsapp_open_until = serializers.SerializerMethodField()
    last_message = serializers.CharField(default="")  # only in the list of chats

    class Meta:
        model = Lead
        fields = [
            "id", "name", "phone", "email", "source", "course", "course_id", "stage", "stage_id",
            "stage_kind", "assigned_to", "assigned_to_id", "next_follow_up_at",
            "follow_up_has_time", "last_call_status", "last_call_at", "lost_reason", "student_id",
            "created_at", "closed_at", "wa_last_at", "wa_unread", "whatsapp_open_until",
            "last_message",
        ]  # fmt: skip
        read_only_fields = fields

    def get_whatsapp_open_until(self, obj):
        """Until when anything may be written. After that, only a template."""
        return open_until(obj)


class ActivitySerializer(IdMixin, serializers.ModelSerializer):
    by = serializers.CharField(source="by_user.full_name", default="")

    class Meta:
        model = Activity
        fields = [
            "id", "kind", "text", "direction", "call_status", "duration_minutes", "by",
            "created_at",
        ]  # fmt: skip
        read_only_fields = fields


class PlannedSerializer(serializers.ModelSerializer):
    """A follow-up, as the entry in the history that planned or ended it shows it."""

    class Meta:
        model = FollowUp
        fields = ["status", "due_at", "has_time", "days_late"]
        read_only_fields = fields


class HistorySerializer(ActivitySerializer):
    planned = PlannedSerializer(default=None)
    ended = PlannedSerializer(default=None)

    class Meta(ActivitySerializer.Meta):
        fields = [*ActivitySerializer.Meta.fields, "planned", "ended"]
        read_only_fields = fields


class FollowUpSerializer(IdMixin, serializers.ModelSerializer):
    planned_by = serializers.CharField(source="planned_in.by_user.full_name", default="")
    planned_at = serializers.DateTimeField(source="planned_in.created_at", default=None)
    # Only what was written for it: a call's words, or those of the one before, are about that.
    note = serializers.SerializerMethodField()
    ended = ActivitySerializer(source="ended_in", default=None)

    class Meta:
        model = FollowUp
        fields = [
            "id", "status", "due_at", "has_time", "days_late", "planned_by", "planned_at", "note",
            "ended",
        ]  # fmt: skip
        read_only_fields = fields

    def get_note(self, obj) -> str:
        entry = obj.planned_in
        if entry is None or entry.kind != Activity.Kind.FOLLOW_UP or entry.text == "Planned":
            return ""
        before = getattr(entry, "ended", None)
        return "" if before and before.status == FollowUp.Status.DONE else entry.text


class FinishedFollowUpSerializer(FollowUpSerializer):
    lead = serializers.CharField(source="lead.name")
    lead_id = serializers.UUIDField(source="lead.public_id")
    phone = serializers.CharField(source="lead.phone")

    class Meta(FollowUpSerializer.Meta):
        fields = [*FollowUpSerializer.Meta.fields, "lead", "lead_id", "phone"]
        read_only_fields = fields


class PersonInTouchSerializer(serializers.Serializer):
    name = serializers.CharField()
    calls = serializers.IntegerField()
    connected = serializers.IntegerField()
    follow_ups = serializers.IntegerField()
    late = serializers.IntegerField()
    last_at = serializers.DateTimeField()


class OverviewSerializer(serializers.Serializer):
    calls = serializers.IntegerField()
    connected = serializers.IntegerField()
    follow_ups = serializers.IntegerField()
    late = serializers.IntegerField()
    last_at = serializers.DateTimeField()
    people = PersonInTouchSerializer(many=True)
    next = FollowUpSerializer()


class CallSerializer(ActivitySerializer):
    lead = serializers.CharField(source="lead.name")
    lead_id = serializers.UUIDField(source="lead.public_id")
    phone = serializers.CharField(source="lead.phone")

    class Meta(ActivitySerializer.Meta):
        fields = [*ActivitySerializer.Meta.fields, "lead", "lead_id", "phone"]
        read_only_fields = fields


class IntegrationSerializer(IdMixin, serializers.ModelSerializer):
    assign_to = TenantField(Membership, required=False, allow_null=True)
    assign_to_name = serializers.CharField(
        source="assign_to.user.full_name", default="", read_only=True
    )
    path = serializers.SerializerMethodField()

    class Meta:
        model = Integration
        fields = [
            "id", "name", "source", "assign_to", "assign_to_name", "is_active", "received",
            "last_received_at", "path", "page_id", "problem",
        ]  # fmt: skip
        read_only_fields = ["received", "last_received_at", "page_id", "problem"]

    def get_path(self, obj) -> str:
        """Empty for a Facebook Page: Meta uses one address for all of them."""
        if obj.page_id:
            return ""
        return f"/api/v1/webhooks/leads/{obj.token}/"


class WhatsAppAccountSerializer(serializers.ModelSerializer):
    """For those who set it up. The token and the secret can be written, never read."""

    assign_to = TenantField(Membership, required=False, allow_null=True)
    assign_to_name = serializers.CharField(
        source="assign_to.user.full_name", default="", read_only=True
    )
    callback_url = serializers.SerializerMethodField()

    class Meta:
        model = WhatsAppAccount
        fields = [
            "waba_id", "phone_number_id", "assign_to", "assign_to_name", "callback_url",
            "verify_token", "templates_synced_at",
        ]  # fmt: skip
        read_only_fields = fields

    def get_callback_url(self, obj) -> str:
        return callback_url(obj)


class WhatsAppAccountInput(serializers.Serializer):
    waba_id = serializers.RegexField(r"^\d{5,40}$", error_messages={"invalid": "Digits only."})
    phone_number_id = serializers.RegexField(
        r"^\d{5,40}$", error_messages={"invalid": "Digits only. This is not the phone number."}
    )
    access_token = serializers.CharField(required=False, allow_blank=True, max_length=2000)
    app_secret = serializers.CharField(required=False, allow_blank=True, max_length=200)
    assign_to = TenantField(Membership, required=False, allow_null=True)


class WhatsAppTemplateSerializer(IdMixin, serializers.ModelSerializer):
    class Meta:
        model = WhatsAppTemplate
        fields = [
            "id", "name", "language", "category", "status", "header", "body", "footer",
            "variables", "blocked",
        ]  # fmt: skip
        read_only_fields = fields


class WhatsAppMessageSerializer(IdMixin, serializers.ModelSerializer):
    by = serializers.CharField(source="by_user.full_name", default="")

    class Meta:
        model = WhatsAppMessage
        fields = [
            "id", "is_ours", "text", "template_name", "status", "error", "by", "created_at",
        ]  # fmt: skip
        read_only_fields = fields


class WhatsAppSendInput(serializers.Serializer):
    """Either a text, or a template with what goes in its blanks."""

    text = serializers.CharField(required=False, max_length=4096)
    template = TenantField(WhatsAppTemplate, required=False)
    values = serializers.ListField(
        child=serializers.CharField(max_length=1000), required=False, max_length=50
    )

    def validate(self, data):
        if bool(data.get("text")) == bool(data.get("template")):
            raise serializers.ValidationError("Send a text or a template.")
        return data


# --- what people send ------------------------------------------------------------
class PhoneField(serializers.CharField):
    """Blank, or something with enough digits to call."""

    def __init__(self, **kwargs):
        super().__init__(**{"required": False, "allow_blank": True, "max_length": 20, **kwargs})

    def to_internal_value(self, data) -> str:
        phone = super().to_internal_value(data)
        if phone and not key_of(phone):
            raise serializers.ValidationError("Enter a valid phone number.")
        return phone


class PersonFields(serializers.Serializer):
    """Who the lead is. At least one way to reach them is needed."""

    name = serializers.CharField(max_length=150)
    phone = PhoneField()
    email = serializers.EmailField(required=False, allow_blank=True)

    def validate(self, data):
        if not self.partial and not (data.get("phone") or data.get("email")):
            raise serializers.ValidationError({"phone": ["Enter a phone number or an email."]})
        return data


class LeadInput(PersonFields):
    source = serializers.ChoiceField(Source.choices)
    course = TenantField(Course, required=False, allow_null=True)


class NewLeadInput(LeadInput):
    assigned_to = TenantField(Membership, required=False, allow_null=True)
    note = serializers.CharField(required=False, allow_blank=True, max_length=MAX_NOTE)


class ImportRow(PersonFields):
    source = serializers.CharField(required=False, allow_blank=True)

    def validate_source(self, value: str) -> str:
        """Takes the name people see as well as the stored one."""
        names = {label.lower(): code for code, label in Source.choices}
        value = value.lower()
        if value and value not in names and value not in Source.values:
            raise serializers.ValidationError(f"“{value}” is not a known source.")
        return names.get(value, value)

    def validate_email(self, value: str) -> str:
        return value.lower()


class EnquiryInput(PersonFields):
    """From a website form or another service."""

    course = serializers.CharField(required=False, allow_blank=True, max_length=150)
    message = serializers.CharField(required=False, allow_blank=True, max_length=MAX_NOTE)
    reference = serializers.CharField(required=False, allow_blank=True, max_length=100)


class AssignInput(serializers.Serializer):
    to = TenantField(Membership, allow_null=True)


class MoveInput(serializers.Serializer):
    stage = TenantField(Stage)
    reason = serializers.CharField(required=False, allow_blank=True, max_length=300)


class ManyLeads(serializers.Serializer):
    leads = serializers.ListField(child=serializers.UUIDField(), min_length=1, max_length=100)


class AssignManyInput(ManyLeads, AssignInput):
    pass


class MoveManyInput(ManyLeads, MoveInput):
    pass


class FollowUpInput(serializers.Serializer):
    at = serializers.DateTimeField(required=False, allow_null=True)
    on = serializers.DateField(required=False, allow_null=True)
    note = serializers.CharField(required=False, allow_blank=True, max_length=MAX_NOTE)


class CallInput(serializers.Serializer):
    status = serializers.ChoiceField(CallStatus.choices)
    direction = serializers.ChoiceField(Activity.Direction.choices, required=False)
    duration_minutes = serializers.IntegerField(
        required=False, allow_null=True, min_value=0, max_value=600
    )
    note = serializers.CharField(required=False, allow_blank=True, max_length=MAX_NOTE)
    next_follow_up_at = serializers.DateTimeField(required=False, allow_null=True)
    next_follow_up_on = serializers.DateField(required=False, allow_null=True)


class FinishInput(serializers.Serializer):
    note = serializers.CharField(required=False, allow_blank=True, max_length=MAX_NOTE)
    next_follow_up_at = serializers.DateTimeField(required=False, allow_null=True)
    next_follow_up_on = serializers.DateField(required=False, allow_null=True)


class NoteInput(serializers.Serializer):
    note = serializers.CharField(max_length=MAX_NOTE)


class MetaAnswerInput(serializers.Serializer):
    """What Facebook adds to the address when someone comes back from it."""

    code = serializers.CharField(max_length=2000)
    state = serializers.CharField(max_length=500)


class StageMoveInput(serializers.Serializer):
    up = serializers.BooleanField()
