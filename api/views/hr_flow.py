"""Approvals, requests, loans, extra pay, leaving, lists and letters."""

from django.db.models import Q
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from api import hr_flow_serializers as f
from api import hr_serializers as s
from api.permissions import ANY_MEMBER, can
from api.views.base import SummaryMixin
from api.views.hr import HrViewSet, Mine, SetUpViewSet, asked_day
from common import audit
from hr import (
    approvals,
    inbox,
    leave,
    letters,
    loans,
    people,
    requests,
    selectors,
    settlement,
)
from hr.models import (
    BOOK_KINDS,
    Approval,
    ApprovalStep,
    Employee,
    EmployeeTask,
    JobChange,
    LetterTemplate,
    PayExtra,
    RequestKind,
    Settlement,
    Shift,
    TaskTemplate,
)
from hr.rules import today


# --- approvals ---------------------------
class RulesView(APIView):
    """The steps of each kind of request. There are only as many as there are kinds."""

    required = {"get": "hr.manage", "put": "hr.manage"}
    kinds = [c for c in RequestKind.choices if c[0] not in BOOK_KINDS]

    def get(self, request):
        steps: dict = {k: [] for k, _ in self.kinds}
        rows = ApprovalStep.objects.filter(kind__in=steps)
        for step in rows.select_related("role", "person__membership__user"):
            steps[step.kind].append(f.RuleStepSerializer(step).data)
        return Response(
            [{"kind": kind, "label": label, "steps": steps[kind]} for kind, label in self.kinds]
        )

    def put(self, request):
        data = f.RuleInput(data=request.data)
        data.is_valid(raise_exception=True)
        if data.validated_data["kind"] not in dict(self.kinds):
            raise ValidationError({"kind": ["This is set somewhere else."]})
        approvals.save_steps(request.academy, actor=request.membership, **data.validated_data)
        return self.get(request)


class InboxViewSet(HrViewSet):
    """What waits for me, or ?show=decided. Everyone can be asked, whatever their role."""

    required = dict.fromkeys(("list", "summary", "retrieve", "approve", "decline"), ANY_MEMBER)
    filters = {"kind": "approval__kind"}
    search = ["approval__summary", "approval__employee__full_name"]

    def get_queryset(self):
        me = self.request.membership
        if self.request.query_params.get("show") == "decided":
            return approvals.decided_by(me)
        return approvals.waiting_for(me)

    def list(self, request):
        return self.many(self.get_queryset(), f.InboxSerializer)

    @action(detail=False, methods=["get"])
    def summary(self, request):
        return Response({"waiting": approvals.waiting_for(request.membership).count()})

    def _approval(self) -> Approval:
        """Also for someone who may step in for others, from the request's own page."""
        found = (
            Approval.objects.filter(public_id=self.kwargs["public_id"])
            .select_related("academy", "employee")
            .first()
        )
        if found is None or not inbox.may_see(self.request.membership, found.source_id):
            raise NotFound
        return found

    def retrieve(self, request, public_id):
        """By the approval's ID: what helps to decide."""
        return self.out(f.AboutSerializer, inbox.about(self._approval()))

    def _decide(self, approve: bool):
        data = self.valid(f.DecideInput)
        if not approve and not data.get("note"):
            raise ValidationError({"note": ["Say why."]})
        found = self._approval()
        inbox.decide(found, actor=self.request.membership, approve=approve, **data)
        found = Approval.objects.select_related("employee").get(pk=found.pk)
        return Response({"id": str(found.public_id), "status": found.status})

    @action(detail=True, methods=["post"])
    def approve(self, request, public_id):
        return self._decide(True)

    @action(detail=True, methods=["post"])
    def decline(self, request, public_id):
        return self._decide(False)


# --- requests ---------------------------
class RequestViewSet(SummaryMixin, HrViewSet):
    has_approval = True
    required = dict.fromkeys(("list", "summary", "retrieve"), "hr_request.view")
    search = ["employee__full_name", "employee__membership__user__full_name", "reason"]
    filters = {"employee": "employee__public_id", "kind": "kind"}

    def states(self):
        return selectors.request_states()

    def get_queryset(self):
        return selectors.requests(lambda c: can(self.request, c))

    def list(self, request):
        return self.many(self.get_queryset(), f.RequestSerializer)

    def retrieve(self, request, public_id):
        return self.out(f.RequestSerializer, self.one())


class MyRequestViewSet(Mine, RequestViewSet):
    required = {**Mine.required, "options": ANY_MEMBER}
    filters = {"kind": "kind"}
    search = []

    def get_queryset(self):
        return selectors.requests().filter(employee=self.me)

    def create(self, request):
        data = self.valid(f.RequestInput)
        found = requests.send(self.me, actor=request.membership, **data)
        return self.out(f.RequestSerializer, self.get_queryset().get(pk=found.pk), 201)

    @action(detail=True, methods=["post"])
    def withdraw(self, request, public_id):
        found = requests.withdraw(self.one(), actor=request.membership)
        return self.out(f.RequestSerializer, self.get_queryset().get(pk=found.pk))

    @action(detail=False, methods=["get"], url_path="options")
    def options(self, request):
        """What the form needs: the last day after the usual notice, and the record as it is."""
        me = s.PrivateSerializer(self.me).data
        return Response(
            {
                "notice_ends": requests.notice_ends(request.academy),
                "now": {k: me[k] for k in requests.CHANGEABLE},
            }
        )


# --- loans and extra pay ---------------------------
class LoanViewSet(SummaryMixin, HrViewSet):
    payout = "loan"
    required = {
        "list": "loan.view",
        "summary": "loan.view",
        "retrieve": "loan.view",
        "create": "loan.manage",
        "destroy": "loan.manage",
        "change": "loan.manage",
        "pay_back": "loan.manage",
    }
    search = ["employee__full_name", "employee__membership__user__full_name"]
    filters = {"employee": "employee__public_id"}
    sortable = {"amount": "amount", "added": "created_at"}

    def states(self):
        return selectors.loan_states()

    def get_queryset(self):
        return selectors.loans()

    def list(self, request):
        return self.many(self.get_queryset(), f.LoanSerializer)

    def retrieve(self, request, public_id):
        """With the latest repayments. A loan has at most a few dozen."""
        loan = self.one()
        rows = loan.repayments.select_related("payroll")[:100]
        return Response(
            {
                **self.out(f.LoanSerializer, loan).data,
                "repayments": f.RepaymentSerializer(rows, many=True).data,
            }
        )

    def create(self, request):
        data = self.valid(f.LoanInput)
        loan = loans.grant(data.pop("employee"), actor=request.membership, **data)
        return self.out(f.LoanSerializer, loan, 201)

    def destroy(self, request, public_id):
        loans.drop(self.one(), actor=request.membership)
        return Response(status=204)

    @action(detail=True, methods=["post"])
    def change(self, request, public_id):
        data = self.valid(f.LoanChangeInput)
        return self.out(
            f.LoanSerializer, loans.change(self.one(), actor=request.membership, **data)
        )

    @action(detail=True, methods=["post"], url_path="pay-back")
    def pay_back(self, request, public_id):
        data = self.valid(f.PayBackInput)
        return self.out(
            f.LoanSerializer, loans.pay_back(self.one(), actor=request.membership, **data)
        )


class MyLoanViewSet(Mine, LoanViewSet):
    required = Mine.required
    filters = {}
    search = []
    http_method_names = ["get", "head", "options"]

    def get_queryset(self):
        return super().get_queryset().filter(employee=self.me)


class ExtraViewSet(HrViewSet):
    """Extra pay for one month, ?month=2027-01-01 or all of them."""

    required = {"list": "payroll.view", "create": "payroll.run", "destroy": "payroll.run"}
    search = ["employee__full_name", "employee__membership__user__full_name", "name"]
    filters = {"employee": "employee__public_id"}

    def get_queryset(self):
        return PayExtra.objects.select_related("employee__membership__user", "by_user")

    def list(self, request):
        rows = self.get_queryset()
        if request.query_params.get("month"):
            rows = rows.filter(month=asked_day(request, "month").replace(day=1))
        return self.many(rows, f.ExtraSerializer)

    def create(self, request):
        data = self.valid(f.ExtraInput)
        wanted = set(data.pop("employees"))
        found = list(
            Employee.objects.filter(public_id__in=wanted).select_related(
                "membership__user", "academy"
            )
        )
        if len(found) != len(wanted):
            raise NotFound
        n = loans.give_extra(found, actor=request.membership, **data)
        return Response({"added": n}, status=201)

    def destroy(self, request, public_id):
        loans.remove_extra(self.one(), actor=request.membership)
        return Response(status=204)


# --- leaving ---------------------------
class LeaverViewSet(SummaryMixin, HrViewSet):
    """Those who left or will, and their full and final settlement. IDs are of the employee."""

    payout = "settlement"

    required = dict.fromkeys(
        ("list", "summary", "retrieve", "start", "add_line", "remove_line", "pay", "send"),
        "payroll.pay",
    )
    search = ["shown_name", "code"]
    sortable = {"left": "left_on", "name": "shown_name"}

    def states(self):
        return selectors.leaver_states()

    def get_queryset(self):
        return selectors.leavers()

    def list(self, request):
        return self.many(self.get_queryset(), f.LeaverSerializer)

    def retrieve(self, request, public_id):
        e = self.one()
        found = Settlement.objects.filter(employee=e).prefetch_related("lines").first()
        data = self.out(f.LeaverSerializer, e).data
        data = {**data, "to_check": settlement.to_check(e), "found": None}
        if found:
            data["found"] = {
                "lines": [
                    {
                        "id": str(x.public_id), "kind": x.kind, "source": x.source,
                        "name": x.name, "amount": str(x.amount),
                    }
                    for x in found.lines.all()
                ],
                "net": str(settlement.net(found)),
                "paid_on": found.paid_on, "method_label": found.get_method_display(),
                "reference": found.reference, "note": found.note,
            }  # fmt: skip
        return Response(data)

    @action(detail=True, methods=["post"])
    def start(self, request, public_id):
        """Work it out, or work it out again."""
        settlement.start(self.one(), actor=request.membership)
        return self.retrieve(request, public_id)

    @action(detail=True, methods=["post"], url_path="lines")
    def add_line(self, request, public_id):
        data = self.valid(f.SettlementLineInput)
        settlement.add_line(self.one(), actor=request.membership, **data)
        return self.retrieve(request, public_id)

    @action(detail=True, methods=["delete"], url_path="lines/(?P<line_id>[0-9a-f-]{36})")
    def remove_line(self, request, public_id, line_id):
        settlement.remove_line(self.one(), line_id, actor=request.membership)
        return self.retrieve(request, public_id)

    @action(detail=True, methods=["post"])
    def send(self, request, public_id):
        """Ask Accounts to pay it."""
        settlement.send(self.one(), actor=request.membership)
        return self.retrieve(request, public_id)

    @action(detail=True, methods=["post"])
    def pay(self, request, public_id):
        """Close one that leaves nothing to pay. Accounts pays the others."""
        data = self.valid(f.SettlementPaidInput)
        settlement.pay(self.one(), actor=request.membership, **data)
        return self.retrieve(request, public_id)


# --- lists, history and letters ---------------------------
class TaskViewSet(HrViewSet):
    required = {
        "list": "staff.view",
        **dict.fromkeys(("create", "tick", "destroy"), "staff.update"),
    }
    search = ["name", "employee__full_name", "employee__membership__user__full_name"]
    filters = {"employee": "employee__public_id", "when": "when"}

    def states(self):
        return {"open": Q(done_at=None), "done": Q(done_at__isnull=False)}

    def get_queryset(self):
        return EmployeeTask.objects.select_related("employee__membership__user", "done_by")

    def list(self, request):
        return self.many(self.get_queryset(), f.TaskSerializer)

    def create(self, request):
        found = EmployeeTask.objects.create(academy=request.academy, **self.valid(f.TaskInput))
        return self.out(f.TaskSerializer, found, 201)

    @action(detail=True, methods=["post", "delete"])
    def tick(self, request, public_id):
        done = request.method == "POST"
        return self.out(
            f.TaskSerializer, people.tick(self.one(), actor=request.membership, done=done)
        )

    def destroy(self, request, public_id):
        self.one().delete()
        return Response(status=204)


class TaskTemplateViewSet(SetUpViewSet):
    model, serializer = TaskTemplate, f.TaskTemplateSerializer
    filters = {"id": "public_id", "when": "when"}


class HistoryViewSet(HrViewSet):
    required = {"list": "staff.view"}
    filters = {"employee": "employee__public_id"}

    def list(self, request):
        return self.many(JobChange.objects.select_related("by_user"), f.ChangeSerializer)


class LetterTemplateViewSet(SetUpViewSet):
    model, serializer = LetterTemplate, f.LetterTemplateSerializer

    @property
    def required(self):
        return dict.fromkeys(("list", "create", "partial_update", "destroy"), "letter.manage")

    def write(self, item):
        return audit.save_and_record(item, "letter_template", ["name"], actor=self.request.user)


class LetterViewSet(HrViewSet):
    required = dict.fromkeys(("list", "retrieve", "create", "fill"), "letter.manage")
    search = ["title", "employee__full_name", "employee__membership__user__full_name"]
    filters = {"employee": "employee__public_id"}
    sortable = {"day": "day", "number": "number"}

    def get_queryset(self):
        return selectors.letters()

    def list(self, request):
        return self.many(self.get_queryset(), f.LetterRow)

    def retrieve(self, request, public_id):
        return self.out(f.LetterSerializer, self.one())

    @action(detail=False, methods=["post"])
    def fill(self, request):
        """The words of a template with this person's details, to change before it is given."""
        data = self.valid(f.FillInput)
        employee, template = data["employee"], data["template"]
        sees = can(request, "salary.view") or "{salary}" not in template.body
        return Response(
            {
                "title": template.name,
                "body": letters.fill(template, employee, with_salary=sees),
                "day": today(request.academy),
            }
        )

    def create(self, request):
        data = self.valid(f.LetterInput)
        found = letters.write(data.pop("employee"), actor=request.membership, **data)
        return self.out(f.LetterSerializer, found, 201)


class MyLetterViewSet(Mine, LetterViewSet):
    required = {"list": ANY_MEMBER, "retrieve": ANY_MEMBER}
    filters = {}
    search = []

    def get_queryset(self):
        return super().get_queryset().filter(employee=self.me)


class ShiftViewSet(SetUpViewSet):
    model, serializer = Shift, f.ShiftSerializer


# --- my attendance and salary ---------------------------
class MyAttendanceView(Mine, APIView):
    """One month, ?month=. POST checks in, or out with ?out=1."""

    required = {"get": ANY_MEMBER, "post": ANY_MEMBER}

    def get(self, request):
        return Response(leave.month_of(self.me, asked_day(request, "month")))

    def post(self, request):
        data = f.PlaceInput(data=request.data)
        data.is_valid(raise_exception=True)
        do = leave.check_out if request.query_params.get("out") else leave.check_in
        found = do(self.me, place=data.validated_data.get("place", ""))
        return Response(
            {"day": found.day, "in_at": found.in_at, "out_at": found.out_at, "late": found.late}
        )


class MySalaryViewSet(Mine, HrViewSet):
    required = {"list": ANY_MEMBER}

    def list(self, request):
        rows = self.me.salaries.select_related("by_user").prefetch_related("lines__component")
        return self.paginated(rows, s.SalarySerializer)
