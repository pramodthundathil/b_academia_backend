"""The CRM. Every academy has its own leads, calls, stages and integrations."""

import csv
import io

from django.db.models import Count, Q
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from api.crm_serializers import (
    AgentSerializer,
    AssignInput,
    AssignManyInput,
    CallInput,
    CallSerializer,
    EnquiryInput,
    FinishedFollowUpSerializer,
    FinishInput,
    FollowUpInput,
    FollowUpSerializer,
    HistorySerializer,
    ImportRow,
    IntegrationSerializer,
    LeadInput,
    LeadSerializer,
    MetaAnswerInput,
    MoveInput,
    MoveManyInput,
    NewLeadInput,
    NoteInput,
    OverviewSerializer,
    PerformanceSerializer,
    StageMoveInput,
    StageSerializer,
    WhatsAppAccountInput,
    WhatsAppAccountSerializer,
    WhatsAppMessageSerializer,
    WhatsAppSendInput,
    WhatsAppTemplateSerializer,
)
from api.permissions import can
from api.views.base import SummaryMixin, TenantViewSet
from common.exceptions import BusinessError
from crm import meta, meta_leads, performance, selectors, services, stages, whatsapp
from crm.models import Integration, Stage, WhatsAppAccount, WhatsAppTemplate
from rbac.models import Membership

MAX_IMPORT_ROWS = 1000
MAX_IMPORT_BYTES = 1024 * 1024


def asked_period(request, prefix: str = "") -> performance.Period:
    """The days in ?from= and ?to=, both included."""
    days = {}
    for name in (f"{prefix}from", f"{prefix}to"):
        if value := request.query_params.get(name):
            try:
                days[name] = serializers.DateField().run_validation(value)
            except ValidationError as error:
                raise ValidationError({name: error.detail}) from None
    found = performance.period(request.academy, days.get(f"{prefix}from"), days.get(f"{prefix}to"))
    if found.first > found.last:
        raise ValidationError({f"{prefix}from": ["Choose a day before the last one."]})
    if (found.last - found.first).days >= performance.MOST_DAYS:
        raise ValidationError({f"{prefix}from": ["Choose a year or less."]})
    return found


class CrmDashboardView(APIView):
    required = {"get": "lead.view"}

    def get(self, request):
        return Response(selectors.dashboard(request.membership))


class LeadViewSet(SummaryMixin, TenantViewSet):
    required = {
        "list": "lead.view",
        "summary": "lead.view",
        "stages": "lead.view",
        "assign_many": "lead.assign",
        "move_many": "lead.update",
        "retrieve": "lead.view",
        "activity": "lead.view",
        "whatsapp": "lead.view",
        "whatsapp_read": "lead.view",
        "send_whatsapp": "lead.update",
        "follow_ups": "lead.view",
        "overview": "lead.view",
        "create": "lead.create",
        "import_csv": "lead.create",
        "partial_update": "lead.update",
        "move": "lead.update",
        "call": "lead.update",
        "note": "lead.update",
        "follow_up": "lead.update",
        "finish_follow_up": "lead.update",
        "convert": "student.create",
        "assign": "lead.assign",
        "destroy": "lead.delete",
    }
    search = ["name", "phone", "email"]
    filters = {
        "stage": "stage__public_id",
        "source": "source",
        "assigned_to": "assigned_to__public_id",
        "course": "course__public_id",
        "call_status": "last_call_status",
    }
    sortable = {
        "name": "name",
        "added": "created_at",
        "follow_up": "next_follow_up_at",
        "called": "last_call_at",
        "chat": "wa_last_at",
        "closed": "closed_at",
    }

    def states(self):
        return selectors.lead_states(self.request.academy)

    def get_queryset(self):
        return selectors.with_names(selectors.leads_for(self.request.membership))

    def rows_to_count(self):
        return selectors.leads_for(self.request.membership)

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        if self.request.query_params.get("planned"):
            queryset = queryset.filter(next_follow_up_at__isnull=False)
        if self.request.query_params.get("chats"):
            queryset = queryset.filter(wa_last_at__isnull=False)
        if self.request.query_params.get("closed_from"):
            period = asked_period(self.request, "closed_")
            queryset = queryset.filter(period.within("closed_at"))
        if self.request.query_params.get("added_from"):
            period = asked_period(self.request, "added_")
            queryset = queryset.filter(period.within("created_at"))
        return queryset

    def _lead(self):
        """Not get_object(): that would use the list's filters to look for the lead."""
        lead = self.get_queryset().filter(public_id=self.kwargs["public_id"]).first()
        if lead is None:
            raise NotFound
        return lead

    def _many(self, public_ids) -> list:
        """Every one of these leads, or none if this person cannot see one of them."""
        wanted = set(public_ids)
        rows = self.get_queryset().select_related("stage", "academy", "assigned_to__user")
        leads = list(rows.filter(public_id__in=wanted).order_by("pk"))
        if len(leads) != len(wanted):
            raise NotFound
        return leads

    @action(detail=False, methods=["get"])
    def stages(self, request):
        """How many leads of the list are in each stage."""
        return Response(selectors.by_stage(self.filter_queryset(self.rows_to_count())))

    @action(detail=False, methods=["post"], url_path="assign-many")
    def assign_many(self, request):
        data = self.valid(AssignManyInput)
        leads = self._many(data["leads"])
        n = services.assign_leads(leads, actor=request.membership, to=data["to"])
        return Response({"changed": n})

    @action(detail=False, methods=["post"], url_path="move-many")
    def move_many(self, request):
        data = self.valid(MoveManyInput)
        leads = self._many(data.pop("leads"))
        return Response({"changed": services.move_leads(leads, actor=request.membership, **data)})

    def _answer(self, lead, status=200) -> Response:
        """Read again, because giving a lead away can take it out of this person's sight."""
        fresh = self.get_queryset().filter(pk=lead.pk).first()
        return Response(LeadSerializer(fresh).data if fresh else {}, status=status)

    def list(self, request):
        rows = self.filter_queryset(self.get_queryset())
        if request.query_params.get("chats"):
            rows = selectors.with_last_message(rows)
        return self.paginated(rows, LeadSerializer)

    def retrieve(self, request, public_id):
        return Response(LeadSerializer(self._lead()).data)

    def create(self, request):
        data = self.valid(NewLeadInput)
        return self._answer(
            services.create_lead(request.academy, actor=request.membership, **data), 201
        )

    def partial_update(self, request, public_id):
        data = self.valid(LeadInput, partial=True)
        return self._answer(services.update_lead(self._lead(), actor=request.membership, **data))

    def destroy(self, request, public_id):
        services.delete_lead(self._lead(), actor=request.membership)
        return Response(status=204)

    @action(detail=True, methods=["get"])
    def activity(self, request, public_id):
        rows = selectors.history(self._lead())
        if kind := request.query_params.get("kind"):
            rows = rows.filter(kind=kind)
        return self.paginated(rows, HistorySerializer)

    @action(detail=True, methods=["get"], url_path="follow-ups")
    def follow_ups(self, request, public_id):
        return self.paginated(selectors.follow_ups(self._lead()), FollowUpSerializer)

    @action(detail=True, methods=["get"])
    def overview(self, request, public_id):
        return Response(OverviewSerializer(selectors.overview(self._lead())).data)

    @action(detail=True, methods=["get"])
    def whatsapp(self, request, public_id):
        """The chat, the latest message first."""
        rows = self._lead().whatsapp_messages.select_related("by_user")
        return self.paginated(rows, WhatsAppMessageSerializer)

    @whatsapp.mapping.post
    def send_whatsapp(self, request, public_id):
        lead, data = self._lead(), self.valid(WhatsAppSendInput)
        if template := data.get("template"):
            message = whatsapp.send_template(
                lead,
                actor=request.membership,
                template=template,
                values=data.get("values", []),
            )
        else:
            message = whatsapp.send_text(lead, actor=request.membership, text=data["text"])
        return Response(WhatsAppMessageSerializer(message).data, status=201)

    @action(detail=True, methods=["post"], url_path="whatsapp-read")
    def whatsapp_read(self, request, public_id):
        whatsapp.mark_read(self._lead())
        return Response(status=204)

    @action(detail=True, methods=["post"])
    def assign(self, request, public_id):
        to = self.valid(AssignInput)["to"]
        return self._answer(services.assign_lead(self._lead(), actor=request.membership, to=to))

    @action(detail=True, methods=["post"])
    def move(self, request, public_id):
        data = self.valid(MoveInput)
        return self._answer(services.move_lead(self._lead(), actor=request.membership, **data))

    @action(detail=True, methods=["post"])
    def call(self, request, public_id):
        lead = self._lead()
        services.log_call(lead, actor=request.membership, **self.valid(CallInput))
        return self._answer(lead, 201)

    @action(detail=True, methods=["post"])
    def note(self, request, public_id):
        lead = self._lead()
        services.add_note(lead, actor=request.membership, **self.valid(NoteInput))
        return self._answer(lead, 201)

    @action(detail=True, methods=["post"], url_path="follow-up")
    def follow_up(self, request, public_id):
        data = self.valid(FollowUpInput)
        return self._answer(services.plan_follow_up(self._lead(), actor=request.membership, **data))

    @action(detail=True, methods=["post"], url_path="follow-up/done")
    def finish_follow_up(self, request, public_id):
        data = self.valid(FinishInput)
        return self._answer(
            services.finish_follow_up(self._lead(), actor=request.membership, **data)
        )

    @action(detail=True, methods=["post"])
    def convert(self, request, public_id):
        if not can(request, "lead.update"):
            raise PermissionDenied
        return self._answer(services.convert(self._lead(), actor=request.membership))

    @action(detail=False, methods=["post"], url_path="import")
    def import_csv(self, request):
        """Add leads from a CSV with the columns name, phone, email and source."""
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
        columns = set(reader.fieldnames or [])
        if "name" not in columns or not columns & {"phone", "email"}:
            raise ValidationError({"file": ["The first row must be: name,phone,email,source"]})
        if not rows:
            raise ValidationError({"file": ["The file has no leads."]})
        if len(rows) > MAX_IMPORT_ROWS:
            raise ValidationError({"file": [f"Import up to {MAX_IMPORT_ROWS} leads at a time."]})
        problems, valid = [], []
        for number, row in enumerate(rows, start=2):
            s = ImportRow(data={k: (row.get(k) or "").strip() for k in ImportRow().fields})
            if s.is_valid():
                valid.append(s.validated_data)
            else:
                text = "; ".join(f"{k}: {v[0]}" for k, v in s.errors.items())
                problems.append(f"Row {number}: {text}")
        if problems:
            raise ValidationError({"file": problems[:20]})
        result = services.import_leads(request.academy, actor=request.membership, rows=valid)
        return Response(result, status=201)


def done_by(agent: str):
    """The user behind ?agent=, a member of this academy."""
    return Membership.objects.filter(public_id=agent).values("user")


class CallViewSet(SummaryMixin, TenantViewSet):
    required = {"list": "lead.view", "summary": "lead.view"}
    search = ["lead__name", "lead__phone", "text"]
    filters = {"status": "call_status", "direction": "direction"}
    sortable = {"when": "created_at"}

    def states(self):
        return selectors.call_states(self.request.academy)

    def get_queryset(self):
        return selectors.calls_for(self.request.membership)

    def filter_queryset(self, queryset):
        queryset, params = super().filter_queryset(queryset), self.request.query_params
        if agent := params.get("agent"):
            queryset = queryset.filter(by_user__in=done_by(agent))
        if params.get("from") or params.get("to"):
            queryset = queryset.filter(asked_period(self.request).within("created_at"))
        return queryset

    def list(self, request):
        return self.paginated(self.filter_queryset(self.get_queryset()), CallSerializer)


class FinishedFollowUpViewSet(TenantViewSet):
    required = {"list": "lead.view"}
    search = ["lead__name", "lead__phone", "ended_in__text"]
    sortable = {"when": "ended_in__created_at"}

    def states(self):
        return {"late": Q(days_late__gt=0), "on_time": Q(days_late=0)}

    def get_queryset(self):
        return selectors.finished_follow_ups(self.request.membership)

    def filter_queryset(self, queryset):
        queryset, params = super().filter_queryset(queryset), self.request.query_params
        if agent := params.get("agent"):
            queryset = queryset.filter(ended_in__by_user__in=done_by(agent))
        if params.get("from") or params.get("to"):
            period = asked_period(self.request)
            queryset = queryset.filter(period.within("ended_in__created_at"))
        return queryset

    def list(self, request):
        rows = self.filter_queryset(self.get_queryset())
        return self.paginated(rows, FinishedFollowUpSerializer)


class PerformanceViewSet(TenantViewSet):
    """Calls and conversions of each person. Without `lead.view_all`, only one's own."""

    required = {
        "list": "lead.view_all",
        "summary": "lead.view_all",
        "retrieve": "lead.view",
        "me": "lead.view",
    }

    def get_queryset(self):
        members = Membership.objects.select_related("user", "role").exclude(
            role__base_type="student"
        )
        me = self.request.membership
        return members if selectors.sees_all(me) else members.filter(pk=me.pk)

    def list(self, request):
        """The leaderboard, in the order of ?by=."""
        rows = performance.leaderboard(asked_period(request), request.query_params.get("by", ""))
        return self.paginated(rows, PerformanceSerializer)

    @action(detail=False, methods=["get"])
    def summary(self, request):
        return Response(performance.report(asked_period(request)))

    def _one(self, member) -> Response:
        period = asked_period(self.request)
        return Response(
            {
                **AgentSerializer(member).data,
                **performance.report(period, member),
                **performance.ranks(period, member),
                "stages": performance.stages_now(member),
            }
        )

    def retrieve(self, request, public_id):
        return self._one(self.get_object())

    @action(detail=False, methods=["get"])
    def me(self, request):
        return self._one(request.membership)


class AgentViewSet(TenantViewSet):
    """People leads can be given to, for a dropdown."""

    required = {"list": "lead.view"}
    search = ["user__full_name"]
    filters = {"id": "public_id"}

    def get_queryset(self):
        return selectors.agents()

    def list(self, request):
        return self.paginated(self.filter_queryset(self.get_queryset()), AgentSerializer)


class StageViewSet(TenantViewSet):
    required = {
        "list": "lead.view",
        "create": "crm.manage",
        "partial_update": "crm.manage",
        "move": "crm.manage",
        "destroy": "crm.manage",
    }
    search = ["name"]
    filters = {"id": "public_id"}

    def get_queryset(self):
        return Stage.objects.select_related("academy").order_by("order", "id")

    def list(self, request):
        rows = self.filter_queryset(self.get_queryset())
        if can(request, "crm.manage"):  # for others the number would include leads they cannot see
            rows = rows.annotate(lead_count=Count("leads"))
        return self.paginated(rows, StageSerializer)

    def create(self, request):
        name = self.valid(StageSerializer)["name"]
        stage = stages.add_stage(request.academy, actor=request.user, name=name)
        return Response(StageSerializer(stage).data, status=201)

    def partial_update(self, request, public_id):
        name = self.valid(StageSerializer)["name"]
        stage = stages.rename_stage(self.get_object(), actor=request.user, name=name)
        return Response(StageSerializer(stage).data)

    @action(detail=True, methods=["post"])
    def move(self, request, public_id):
        stages.move_stage(self.get_object(), **self.valid(StageMoveInput))
        return Response(status=204)

    def destroy(self, request, public_id):
        stages.delete_stage(self.get_object(), actor=request.user)
        return Response(status=204)


class IntegrationViewSet(TenantViewSet):
    required = dict.fromkeys(["list", "create", "partial_update", "renew", "destroy"], "crm.manage")
    search = ["name"]

    def get_queryset(self):
        return Integration.objects.select_related("academy", "assign_to__user")

    def list(self, request):
        return self.paginated(self.filter_queryset(self.get_queryset()), IntegrationSerializer)

    def create(self, request):
        item = services.save_integration(
            Integration(academy=request.academy),
            actor=request.user,
            **self.valid(IntegrationSerializer),
        )
        return Response(IntegrationSerializer(item).data, status=201)

    def partial_update(self, request, public_id):
        data = self.valid(IntegrationSerializer, partial=True)
        item = services.save_integration(self.get_object(), actor=request.user, **data)
        return Response(IntegrationSerializer(item).data)

    @action(detail=True, methods=["post"])
    def renew(self, request, public_id):
        item = self.get_object()
        if item.page_id:
            raise BusinessError("A Facebook Page has no address of its own.")
        item = services.renew_token(item, actor=request.user)
        return Response(IntegrationSerializer(item).data)

    def destroy(self, request, public_id):
        item = self.get_object()
        if item.page_id:
            meta_leads.disconnect(item)
        services.delete_integration(item, actor=request.user)
        return Response(status=204)


class WhatsAppView(APIView):
    """The academy's own WhatsApp number."""

    required = {"get": "lead.view", "put": "crm.manage", "delete": "crm.manage"}

    def _account(self):
        return WhatsAppAccount.objects.select_related("academy", "assign_to__user").first()

    def _answer(self, account) -> Response:
        if account is None:
            return Response({"connected": False})
        data = {
            "connected": True,
            "number": account.display_number,
            "name": account.verified_name,
            "problem": account.problem,
        }
        if can(self.request, "crm.manage"):
            data["setup"] = WhatsAppAccountSerializer(account).data
        return Response(data)

    def get(self, request):
        return self._answer(self._account())

    def put(self, request):
        s = WhatsAppAccountInput(data=request.data)
        s.is_valid(raise_exception=True)
        whatsapp.connect(request.membership, **s.validated_data)
        return self._answer(self._account())

    def delete(self, request):
        account = self._account()
        if account is None:
            raise NotFound
        whatsapp.disconnect(account, actor=request.user)
        return Response(status=204)


class WhatsAppTemplateViewSet(TenantViewSet):
    required = {"list": "lead.view", "sync": "crm.manage"}
    search = ["name", "body"]
    filters = {"id": "public_id", "status": "status", "category": "category"}

    def get_queryset(self):
        return WhatsAppTemplate.objects.all()

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        if self.request.query_params.get("sendable"):
            queryset = queryset.filter(status="approved", blocked="")
        return queryset

    def list(self, request):
        return self.paginated(self.filter_queryset(self.get_queryset()), WhatsAppTemplateSerializer)

    @action(detail=False, methods=["post"])
    def sync(self, request):
        """Read the templates again from WhatsApp."""
        account = WhatsAppAccount.objects.first()
        if account is None:
            raise BusinessError("Your academy's WhatsApp is not connected.")
        return Response({"found": whatsapp.sync_templates(account)})


class MetaView(APIView):
    """GET: can Facebook be connected? POST: where to go to allow it."""

    required = {"get": "crm.manage", "post": "crm.manage"}

    def get(self, request):
        return Response({"ready": meta.is_ready()})

    def post(self, request):
        return Response({"url": meta_leads.start(request.membership)})


class MetaFinishView(APIView):
    required = {"post": "crm.manage"}

    def post(self, request):
        s = MetaAnswerInput(data=request.data)
        s.is_valid(raise_exception=True)
        return Response(meta_leads.finish(request.membership, **s.validated_data))


# --- leads sent by a website or another service -------------------------------------
class EnquiryThrottle(SimpleRateThrottle):
    """By address, because one service sends for many academies from the same computers."""

    rate = "60/min"

    def get_cache_key(self, request, view):
        return f"enquiry:{view.kwargs['token']}"


OTHER_NAMES = {
    "name": ["full_name", "fullname", "your-name"],
    "phone": ["phone_number", "mobile", "mobile_number", "your-phone"],
    "email": ["email_address", "your-email"],
    "message": ["note", "comments", "your-message"],
    "course": ["course_name", "program"],
    "reference": ["id", "lead_id", "leadgen_id"],
}


def _enquiry(data) -> dict:
    """Takes the field names common forms use, and ignores the rest."""
    found = {}
    for name, others in OTHER_NAMES.items():
        value = next((v for k in (name, *others) if (v := data.get(k)) not in (None, "")), None)
        if isinstance(value, (str, int)):
            found[name] = str(value).strip()
    if "name" not in found:
        parts = [data.get("first_name"), data.get("last_name")]
        found["name"] = " ".join(p.strip() for p in parts if isinstance(p, str)).strip()
    found["name"] = found["name"] or found.get("phone") or found.get("email") or ""
    for name, most in {"name": 150, "course": 150, "message": services.MAX_NOTE}.items():
        found[name] = found.get(name, "")[:most]  # a long message must not lose the lead
    return found


class EnquiryView(APIView):
    """POST a lead to an academy's own address. The secret address is what proves who it is for;
    it can only add leads, never read them."""

    authentication_classes = []
    permission_classes = [AllowAny]
    parser_classes = [JSONParser, FormParser, MultiPartParser]
    throttle_classes = [EnquiryThrottle]

    def post(self, request, token):
        integration = services.integration_for(token)
        if integration is None or integration.academy.status == "cancelled":
            raise NotFound
        if integration.academy.status == "suspended":
            raise PermissionDenied("This academy is suspended.")
        if not hasattr(request.data, "get"):
            raise ValidationError("Send one lead at a time.")
        s = EnquiryInput(data=_enquiry(request.data))
        s.is_valid(raise_exception=True)
        services.receive(integration, s.validated_data)
        return Response({"received": True}, status=201)

    def finalize_response(self, request, response, *args, **kwargs):
        """A form on any website may send here from the visitor's browser."""
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Access-Control-Allow-Origin"] = "*"
        response["Access-Control-Allow-Headers"] = "Content-Type"
        response["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        return response
