"""The Accounts panel. Each academy sees only its own books."""

import csv
import io
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Count, F, Min, Q, Sum
from django.db.models.functions import Coalesce
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from api import accounts_serializers as a
from api.permissions import ANY_MEMBER, can
from api.serializers import AuditSerializer
from api.views.base import SummaryMixin
from api.views.hr import HrViewSet, safe_cell
from api.views.hr_flow import RulesView
from common import audit
from common.models import AuditLog
from hr.models import BOOK_KINDS, RequestKind
from ledger import bank, gst, payouts, reports, services, trade, vouchers
from ledger.bank_files import MAX_BYTES
from ledger.models import (
    NOT_ON_LINES,
    RESULT,
    AccountCode,
    BankCheck,
    BankLine,
    BankMatch,
    BankStatement,
    Bill,
    Group,
    GstReturn,
    JournalEntry,
    Ledger,
    Party,
    Payout,
    Receipt,
    TaxCode,
    TaxLine,
    Voucher,
    Year,
)

PANEL = (
    "books.view", "books.manage", "books.close", "books.export", "books.audit", "voucher.create",
    "voucher.approve", "payout.view", "payout.approve", "payout.pay", "bill.manage",
    "invoice.manage", "receipt.manage", "gst.manage", "bank.match",
)  # fmt: skip
# May choose a ledger.
PICK = (
    "books.view", "books.manage", "voucher.create", "payout.pay", "bill.manage", "invoice.manage",
    "receipt.manage", "bank.match",
)  # fmt: skip
MAX_DAYS = 366 * 3


def asked(request, name: str, default: date | None) -> date | None:
    text = request.query_params.get(name)
    if not text:
        return default
    try:
        return serializers.DateField().run_validation(text)
    except ValidationError as error:
        raise ValidationError({name: error.detail}) from None


def period(request) -> tuple[date, date]:
    """?from= and ?to=. Left out: this financial year until today."""
    now = services.today(request.academy)
    last = asked(request, "to", now)
    first = asked(request, "from", services.year_dates(services.books_of(request.academy), last)[0])
    if first > last:
        raise ValidationError({"to": ["This is before the first day."]})
    if (last - first).days > MAX_DAYS:
        raise ValidationError({"to": ["Choose three years at most."]})
    return first, last


def as_file(request, name: str, head: list[str], rows) -> Response:
    """A file for a spreadsheet, as its name and text, like the payroll register."""
    if not can(request, "books.export"):
        raise PermissionDenied
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(head)
    for row in rows:
        writer.writerow(["" if v is None else safe_cell("", v) for v in row])
    audit.record(
        "books.downloaded", services.books_of(request.academy), actor=request.user,
        academy=request.academy, after={"file": name},
    )  # fmt: skip
    return Response({"name": f"{name}.csv", "text": out.getvalue()})


def exact(found):
    """Money as text, so that no cent is lost on the way to the browser."""
    if isinstance(found, dict):
        return {k: exact(v) for k, v in found.items()}
    if isinstance(found, list):
        return [exact(v) for v in found]
    return f"{found:.2f}" if isinstance(found, Decimal) else found


def wants_file(request) -> bool:
    return bool(request.query_params.get("file"))


class DashboardView(APIView):
    required = {"get": PANEL}

    def get(self, request):
        found = reports.dashboard(request.academy, request.membership, lambda c: can(request, c))
        if "latest" in found:
            found["latest"] = a.EntrySerializer(found["latest"], many=True).data
        return Response(exact(found))


# --- settings ---------------------------
class SettingsView(APIView):
    required = {"get": PANEL, "patch": "books.manage"}

    def get(self, request):
        return Response(a.BooksSerializer(services.books_of(request.academy)).data)

    def patch(self, request):
        found = a.BooksSerializer(data=request.data, partial=True)
        found.is_valid(raise_exception=True)
        books = services.change_settings(
            request.academy, actor=request.membership, **found.validated_data
        )
        return Response(a.BooksSerializer(books).data)


class LockView(APIView):
    required = {"post": "books.close"}

    def post(self, request):
        found = a.LockInput(data=request.data)
        found.is_valid(raise_exception=True)
        books = services.lock_until(
            request.academy, found.validated_data["until"], actor=request.membership,
            reason=found.validated_data.get("note", ""),
        )  # fmt: skip
        return Response(a.BooksSerializer(books).data)


class AccountsRulesView(RulesView):
    required = {"get": "books.manage", "put": "books.manage"}
    kinds = [c for c in RequestKind.choices if c[0] in BOOK_KINDS]


class YearViewSet(HrViewSet):
    required = {"list": PANEL, "close": "books.close", "reopen": "books.close"}

    def get_queryset(self):
        return Year.objects.select_related("closed_by", "academy")

    def list(self, request):
        services.year_of(request.academy, services.today(request.academy))
        return self.many(self.get_queryset(), a.YearSerializer)

    @action(detail=True, methods=["post"])
    def close(self, request, public_id):
        return self.out(a.YearSerializer, services.close_year(self.one(), actor=request.membership))

    @action(detail=True, methods=["post"])
    def reopen(self, request, public_id):
        why = self.valid(a.WhyInput)["note"]
        found = services.reopen_year(self.one(), actor=request.membership, reason=why)
        return self.out(a.YearSerializer, found)


# --- the chart ---------------------------
class ChartViewSet(HrViewSet):
    """Groups and ledgers are changed the same way."""

    model = None
    serializer = None
    required = {
        "list": PICK,
        **dict.fromkeys(("create", "partial_update", "destroy"), "books.manage"),
    }

    def create(self, request):
        item = self.model(academy=request.academy, **self.valid(self.serializer))
        return self.out(self.serializer, self.save(item), 201)

    def partial_update(self, request, public_id):
        item = self.one()
        for key, value in self.valid(self.serializer, instance=item, partial=True).items():
            setattr(item, key, value)
        return self.out(self.serializer, self.save(item))


class GroupViewSet(ChartViewSet):
    model, serializer = Group, a.GroupSerializer
    search = ["name"]
    filters = {"id": "public_id", "kind": "kind"}

    def get_queryset(self):
        return Group.objects.select_related("parent").annotate(used=Count("ledgers"))

    def list(self, request):
        return self.many(self.get_queryset(), a.GroupSerializer)

    def save(self, item):
        return services.save_group(item, actor=self.request.membership)

    def destroy(self, request, public_id):
        services.delete_group(self.one(), actor=request.membership)
        return Response(status=204)


class LedgerViewSet(ChartViewSet):
    model, serializer = Ledger, a.LedgerSerializer
    search = ["name", "code"]
    filters = {"id": "public_id", "group": "group__public_id", "kind": "group__kind"}
    sortable = {"code": "code", "name": "name"}

    @property
    def required(self):
        return {
            **ChartViewSet.required, "statement": "books.view", "bank": "books.manage",
        }  # fmt: skip

    def get_queryset(self):
        rows = reports.ledgers()
        if self.request.query_params.get("active"):
            rows = rows.filter(is_active=True)
        if self.request.query_params.get("money"):
            rows = rows.exclude(money="")
        if self.request.query_params.get("type") in Ledger.Money.values:
            rows = rows.filter(money=self.request.query_params["type"])
        if self.request.query_params.get("lines"):  # what a bill or an invoice can be for
            rows = rows.filter(money="").exclude(key__in=NOT_ON_LINES)
        return rows

    def list(self, request):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        if can(request, "books.view"):
            held = reports.balances(match=Q(ledger__in=page))
            for ledger in page:
                ledger.balance = held.get(ledger.pk, services.ZERO)
        return self.get_paginated_response(a.LedgerSerializer(page, many=True).data)

    def save(self, item):
        return services.save_ledger(item, actor=self.request.membership)

    def destroy(self, request, public_id):
        services.delete_ledger(self.one(), actor=request.membership)
        return Response(status=204)

    @action(detail=False, methods=["post"])
    def bank(self, request):
        """Add a bank account or a cash box. It gets its place and code in the chart by itself."""
        cash = services.ledger_of(AccountCode.CASH)
        data = {**request.data, "group": str(cash.group.public_id)}
        data["code"] = services.next_code(cash)
        data.setdefault("money", "bank")
        found = a.LedgerSerializer(data=data)
        found.is_valid(raise_exception=True)
        if not found.validated_data.get("money"):
            raise ValidationError({"money": ["Choose cash or bank."]})
        item = self.save(Ledger(academy=request.academy, **found.validated_data))
        item.balance = services.ZERO
        return Response(a.LedgerSerializer(item).data, status=201)

    @action(detail=True, methods=["get"])
    def statement(self, request, public_id):
        """Every line of one ledger, oldest first, with the balance after each."""
        ledger = self.one()
        first, last = period(request)
        before, rows, sums = reports.statement(ledger, first, last)
        if wants_file(request):
            lines = (
                (x.entry.date, x.entry.code, x.entry.note, x.detail, x.debit, x.credit,
                 before + x.moved)
                for x in rows.iterator(chunk_size=500)
            )  # fmt: skip
            start = [(first, "", "Opening balance", "", None, None, before)]
            head = ["Date", "Number", "Note", "Detail", "Debit", "Credit", "Balance"]
            name = f"ledger-{ledger.code}-{first}-{last}"
            return as_file(request, name, head, (r for part in (start, lines) for r in part))
        page = self.paginate_queryset(rows)
        found = self.get_paginated_response(
            a.StatementLine(page, many=True, context={"before": before}).data
        )
        ledger.balance = before + sums["debit"] - sums["credit"]
        found.data |= exact(
            {
                "ledger": a.LedgerSerializer(ledger).data, "from": first, "to": last,
                "before": before, **sums, "after": ledger.balance,
            }
        )  # fmt: skip
        return found


class OpeningView(APIView):
    """What every ledger held when the books began. All of them are saved together, so that debit
    and credit can be compared."""

    required = {"get": "books.view", "put": "books.manage"}

    def _rows(self):
        return (
            reports.ledgers()
            .filter(is_active=True)
            .exclude(group__kind__in=RESULT)
            .order_by("code", "id")
        )

    def get(self, request):
        held = services.openings()
        return Response(
            {
                "day": services.books_of(request.academy).starts_on,
                "lines": [
                    {
                        "ledger": str(x.public_id), "code": x.code, "name": x.name,
                        "group": x.group.name, "amount": str(held.get(x.pk, services.ZERO)),
                        "is_difference": x.key == AccountCode.OPENING,
                    }
                    for x in self._rows()
                ],
            }
        )  # fmt: skip

    def put(self, request):
        data = a.OpeningInput(data=request.data)
        data.is_valid(raise_exception=True)
        lines = data.validated_data["lines"]
        found = ledgers_in(lines)
        amounts = {found[x["ledger"]]: x["debit"] - x["credit"] for x in lines}
        services.set_openings(request.academy, amounts, actor=request.membership)
        return self.get(request)


def ledgers_in(lines: list[dict]) -> dict:
    """The ledgers that lines name, with one query. Another academy's is not found."""
    wanted = {x["ledger"] for x in lines}
    rows = Ledger.objects.filter(public_id__in=wanted).select_related("group")
    found = {x.public_id: x for x in rows}
    if len(found) != len(wanted):
        raise ValidationError({"lines": ["Choose a ledger for each line."]})
    return found


# --- vouchers ---------------------------
class VoucherViewSet(SummaryMixin, HrViewSet):
    """Everyone's for those who may see the books, or only one's own."""

    has_approval = True
    required = {
        **dict.fromkeys(("list", "summary", "retrieve"), ("books.view", "voucher.create")),
        **dict.fromkeys(
            ("create", "partial_update", "submit", "add_file", "remove_file", "correct", "cancel"),
            "voucher.create",
        ),
        # Undoing what is posted needs the same trust as posting it.
        "reverse": "voucher.approve",
    }
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    search = ["note", "reference", "entry__code"]
    filters = {"type": "type"}
    sortable = {"day": "day", "total": "total", "added": "created_at"}

    def states(self):
        return reports.voucher_states()

    def get_queryset(self):
        rows = Voucher.objects.select_related("entry", "by_user", "corrects", "academy")
        if not can(self.request, "books.view"):
            rows = rows.filter(by_user=self.request.user)
        return rows

    def list(self, request):
        return self.many(self.get_queryset(), a.VoucherRow)

    def _again(self, voucher: Voucher, status=200) -> Response:
        rows = self.get_queryset().prefetch_related("lines__ledger", "files__academy")
        return self.out(a.VoucherSerializer, rows.get(pk=voucher.pk), status)

    def retrieve(self, request, public_id):
        return self._again(self.one())

    def _data(self, **kwargs) -> dict:
        data = self.valid(a.VoucherInput, **kwargs)
        if "lines" in data:
            found = ledgers_in(data["lines"])
            data["lines"] = [{**x, "ledger": found[x["ledger"]]} for x in data["lines"]]
        return data

    def create(self, request):
        found = vouchers.create(request.academy, actor=request.membership, **self._data())
        return self._again(found, 201)

    def partial_update(self, request, public_id):
        data = self._data(partial=True)
        data.pop("once", None)
        return self._again(vouchers.update(self.one(), actor=request.membership, **data))

    @action(detail=True, methods=["post"])
    def submit(self, request, public_id):
        return self._again(vouchers.submit(self.one(), actor=request.membership))

    def _with_reason(self, do) -> Response:
        why = self.valid(a.WhyInput)["note"]
        return self._again(do(self.one(), actor=self.request.membership, note=why))

    @action(detail=True, methods=["post"])
    def cancel(self, request, public_id):
        return self._with_reason(vouchers.cancel)

    @action(detail=True, methods=["post"])
    def reverse(self, request, public_id):
        return self._with_reason(vouchers.reverse)

    @action(detail=True, methods=["post"])
    def correct(self, request, public_id):
        return self._again(vouchers.correct(self.one(), actor=request.membership), 201)

    @action(detail=True, methods=["post"], url_path="files")
    def add_file(self, request, public_id):
        voucher = self.one()
        vouchers.add_file(voucher, self.valid(a.FileInput)["file"])
        return self._again(voucher, 201)

    @action(detail=True, methods=["delete"], url_path="files/(?P<file_id>[0-9a-f-]{36})")
    def remove_file(self, request, public_id, file_id):
        voucher = self.one()
        found = voucher.files.select_related("academy").filter(public_id=file_id).first()
        if found is None:
            raise NotFound
        vouchers.remove_file(voucher, found)
        return self._again(voucher)


# --- payments ---------------------------
class PayoutViewSet(SummaryMixin, HrViewSet):
    """What HR and the bills of vendors ask Accounts to pay. Approving is in the inbox, like
    every other approval."""

    has_approval = True
    required = {
        **dict.fromkeys(("list", "summary", "retrieve"), "payout.view"),
        "pay": "payout.pay",
        "let_go": "payout.approve",
        # Checked below, because it depends on what the payment is for.
        "again": ANY_MEMBER,
        "take_back": ANY_MEMBER,
    }
    search = ["payee", "about", "reference"]
    filters = {"kind": "kind", "source": "source_id"}
    sortable = {"amount": "amount", "asked": "created_at", "paid": "paid_on"}

    def states(self):
        return reports.payout_states()

    def get_queryset(self):
        rows = Payout.objects.select_related("academy", "asked_by", "paid_by", "paid_from")
        if vendor := self.request.query_params.get("vendor"):
            vendor = serializers.UUIDField().run_validation(vendor)
            bills = Bill.objects.filter(party__public_id=vendor)
            rows = rows.filter(kind=Payout.Kind.VENDOR, source_id__in=bills.values("public_id"))
        return rows

    def list(self, request):
        return self.many(self.get_queryset(), a.PayoutSerializer)

    def _again(self, payout: Payout) -> Response:
        """One payment with what it is made of and what is posted about it."""
        found = self.get_queryset().get(pk=payout.pk)
        found.found = payouts.details(found)
        found.entries = reports.entries().filter(
            source_id__in=found.found["source_ids"], reverses=None, reversed_by=None
        )
        return self.out(a.PayoutDetail, found)

    def retrieve(self, request, public_id):
        return self._again(self.one())

    @action(detail=True, methods=["post"])
    def pay(self, request, public_id):
        """Record that the money went out. Nothing is sent to a bank."""
        data = self.valid(a.PayInput)
        return self._again(payouts.pay(self.one(), actor=request.membership, **data))

    @action(detail=True, methods=["post"], url_path="let-go")
    def let_go(self, request, public_id):
        why = self.valid(a.WhyInput)["note"]
        return self._again(payouts.let_go(self.one(), actor=request.membership, note=why))

    def _from_hr(self) -> Payout:
        found = self.one()
        self.need(payouts.ASKS[found.kind])
        return found

    @action(detail=True, methods=["post"])
    def again(self, request, public_id):
        """HR sends one that Accounts declined once more."""
        payouts.ask_again(self._from_hr(), actor=request.membership)
        return Response(status=204)

    @action(detail=True, methods=["post"], url_path="take-back")
    def take_back(self, request, public_id):
        found = self._from_hr()
        if found.kind not in payouts.CAN_TAKE_BACK:
            raise ValidationError("Undo it where HR approved it.")
        payouts.take_back(found.kind, found.source_id, actor=request.membership)
        return Response(status=204)


# --- what is posted ---------------------------
class EntryViewSet(HrViewSet):
    """The day book. Also each register, with ?type=."""

    required = {"list": "books.view", "retrieve": "books.view"}
    search = ["code", "note", "reference"]
    filters = {"type": "type", "ledger": "lines__ledger__public_id"}
    sortable = {"date": "date"}

    def get_queryset(self):
        first, last = period(self.request)
        # The sums are worked out after the filter, or a filter by ledger would count one line only.
        return JournalEntry.objects.filter(date__range=(first, last))

    def retrieve(self, request, public_id):
        found = reports.entries().filter(public_id=public_id).first()
        if found is None:
            raise NotFound
        return Response(a.EntrySerializer(found).data)

    def list(self, request):
        found = self.filter_queryset(self.get_queryset()).values("pk")
        rows = reports.entries().filter(pk__in=found)
        if request.query_params.get("ordering") == "date":
            rows = rows.order_by("date", "id")
        if not wants_file(request):
            return self.paginated(rows, a.EntrySerializer)
        first, last = period(request)
        lines = (
            (e.date, e.code, e.get_type_display(), e.note, e.reference, x.ledger.code,
             x.ledger.name, x.debit, x.credit, x.detail)
            for e in rows.order_by("date", "id").iterator(chunk_size=500)
            for x in e.lines.all()
        )  # fmt: skip
        head = ["Date", "Number", "Kind", "Note", "Reference", "Ledger code", "Ledger", "Debit",
                "Credit", "Detail"]  # fmt: skip
        return as_file(request, f"day-book-{first}-{last}", head, lines)


class ReportView(APIView):
    required = {"get": "books.view"}

    def get(self, request, name):
        first, last = period(request)
        if name == "trial-balance":
            found = reports.trial_balance(request.academy, first, last)
            fields = ["opening", "debit", "credit", "closing"]
        elif name == "profit-and-loss":
            found, fields = reports.profit_and_loss(first, last), ["amount"]
        else:
            found, fields = reports.balance_sheet(last), ["amount"]
        if wants_file(request):
            rows = (
                [r["code"], r["name"], r["group"], *(r[f] for f in fields)] for r in found["rows"]
            )
            head = ["Code", "Ledger", "Group", *(f.capitalize() for f in fields)]
            return as_file(request, f"{name}-{first}-{last}", head, rows)
        return Response(exact({"from": first, "to": last, **found}))


AUDITED = (
    "books.", "voucher.", "payout.", "ledger.", "ledger_group.", "approval.steps", "party.",
    "bill.", "invoice.", "receipt.", "gst.", "tax_code.", "bank.",
)  # fmt: skip


class AuditViewSet(HrViewSet):
    """Who did what in the books. Nothing here can be changed or deleted."""

    required = {"list": "books.audit"}
    search = ["object_label", "actor__full_name", "reason"]
    filters = {"what": "object_type"}

    def get_queryset(self):
        match = Q()
        for start in AUDITED:
            match |= Q(action__startswith=start)
        now = services.today(self.request.academy)
        first = asked(self.request, "from", now - timedelta(days=90))
        last = asked(self.request, "to", now)
        return AuditLog.objects.filter(
            match, academy=self.request.academy, created_at__date__range=(first, last)
        ).select_related("actor")

    def list(self, request):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        found = AuditSerializer(page, many=True, context={"labels": {}}).data
        for row, item in zip(found, page, strict=True):
            row["by"] = item.actor.full_name if item.actor else ""
        return self.get_paginated_response(found)


# --- vendors, customers, bills and invoices ---------------------------
class PartyViewSet(HrViewSet):
    """Vendors, or customers: the address says which."""

    kind = ""
    manage = ""
    search = ["name", "phone", "email", "gstin"]
    filters = {"id": "public_id"}
    sortable = {"name": "name", "left": "left"}

    @property
    def required(self):
        return {
            **dict.fromkeys(("list", "retrieve"), ("books.view", self.manage)),
            **dict.fromkeys(("create", "partial_update", "destroy"), self.manage),
        }

    def get_queryset(self):
        owed = Q(bills__status=Bill.Status.POSTED)
        rows = Party.objects.filter(kind=self.kind).select_related("member")
        if self.request.query_params.get("active"):
            rows = rows.filter(is_active=True)
        return rows.annotate(
            left=Coalesce(Sum(F("bills__total") - F("bills__paid"), filter=owed), services.ZERO)
        ).order_by("name", "id")

    def list(self, request):
        return self.many(self.get_queryset(), a.PartySerializer)

    def retrieve(self, request, public_id):
        return self.out(a.PartySerializer, self.one())

    def _save(self, party: Party, data: dict, status=200) -> Response:
        for key, value in data.items():
            setattr(party, key, value)
        trade.save_party(party, actor=self.request.membership)
        return self.out(a.PartySerializer, self.get_queryset().get(pk=party.pk), status)

    def create(self, request):
        party = Party(academy=request.academy, kind=self.kind)
        return self._save(party, self.valid(a.PartySerializer), 201)

    def partial_update(self, request, public_id):
        party = self.one()
        return self._save(party, self.valid(a.PartySerializer, instance=party, partial=True))

    def destroy(self, request, public_id):
        trade.delete_party(self.one(), actor=request.membership)
        return Response(status=204)


class VendorViewSet(PartyViewSet):
    kind, manage = Party.Kind.VENDOR, "bill.manage"


class CustomerViewSet(PartyViewSet):
    kind, manage = Party.Kind.CUSTOMER, "invoice.manage"


class TradeViewSet(SummaryMixin, HrViewSet):
    """Bills and invoices are written the same way."""

    kind = ""
    manage = ""
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    search = ["number", "note", "party__name"]
    filters = {"party": "party__public_id"}
    sortable = {"day": "day", "due": "due_on", "total": "total"}

    @property
    def required(self):
        return {
            **dict.fromkeys(("list", "summary", "retrieve"), ("books.view", self.manage)),
            **dict.fromkeys(
                ("create", "partial_update", "submit", "issue", "ask_payment", "add_file",
                 "remove_file", "cancel"),
                self.manage,
            ),
            "receive": "receipt.manage",
            "credit": ("gst.manage", "bill.manage"),
        }  # fmt: skip

    def states(self):
        return trade.bill_states(self.request.academy)

    def get_queryset(self):
        return (
            Bill.objects.filter(kind=self.kind)
            .select_related("party", "by_user", "academy", "entry")
            .annotate(owed=F("total") - F("paid"))
        )

    def list(self, request):
        return self.many(self.get_queryset(), a.BillRow)

    def _again(self, bill: Bill, status=200) -> Response:
        rows = self.get_queryset().prefetch_related(
            "lines__ledger", "lines__tax", "files__academy", "tax_lines"
        )
        return self.out(a.BillSerializer, rows.get(pk=bill.pk), status)

    def retrieve(self, request, public_id):
        return self._again(self.one())

    def _data(self, **kwargs) -> dict:
        data = self.valid(a.BillInput, **kwargs)
        if "lines" in data:
            found = ledgers_in(data["lines"])
            data["lines"] = [{**x, "ledger": found[x["ledger"]]} for x in data["lines"]]
        return data

    def create(self, request):
        made = trade.create(
            request.academy, actor=request.membership, kind=self.kind, **self._data()
        )
        return self._again(made, 201)

    def partial_update(self, request, public_id):
        data = self._data(partial=True)
        data.pop("once", None)
        return self._again(trade.update(self.one(), actor=request.membership, **data))

    @action(detail=True, methods=["post"])
    def cancel(self, request, public_id):
        bill = self.one()
        if bill.status == Bill.Status.POSTED:  # undoing what is posted needs more trust
            self.need("voucher.approve")
        why = self.valid(a.WhyInput)["note"]
        return self._again(trade.cancel(bill, actor=request.membership, note=why))

    @action(detail=True, methods=["post"], url_path="files")
    def add_file(self, request, public_id):
        bill = self.one()
        trade.add_file(bill, self.valid(a.FileInput)["file"])
        return self._again(bill, 201)

    @action(detail=True, methods=["delete"], url_path="files/(?P<file_id>[0-9a-f-]{36})")
    def remove_file(self, request, public_id, file_id):
        bill = self.one()
        found = bill.files.select_related("academy").filter(public_id=file_id).first()
        if found is None:
            raise NotFound
        trade.remove_file(bill, found)
        return self._again(bill)


class BillViewSet(TradeViewSet):
    kind, manage = Bill.Kind.BILL, "bill.manage"
    has_approval = True
    payout = Payout.Kind.VENDOR

    @action(detail=True, methods=["post"])
    def submit(self, request, public_id):
        return self._again(trade.submit(self.one(), actor=request.membership))

    @action(detail=True, methods=["post"])
    def credit(self, request, public_id):
        """Hold back the GST of a bill that is not in GSTR-2B yet, or count it again."""
        bill = self.one()
        gst.hold(bill, actor=request.membership, **self.valid(a.HoldInput))
        return self._again(bill)

    @action(detail=True, methods=["post"], url_path="pay")
    def ask_payment(self, request, public_id):
        """Ask for the payment. It is paid from the payments, once it is approved."""
        bill, amount = self.one(), self.valid(a.AmountInput)["amount"]
        trade.ask_payment(bill, actor=request.membership, amount=amount)
        return self._again(bill)


class InvoiceViewSet(TradeViewSet):
    kind, manage = Bill.Kind.INVOICE, "invoice.manage"

    @action(detail=True, methods=["post"])
    def issue(self, request, public_id):
        return self._again(trade.issue(self.one(), actor=request.membership))

    @action(detail=True, methods=["post"])
    def receive(self, request, public_id):
        invoice = self.one()
        trade.receive(invoice, actor=request.membership, **self.valid(a.ReceiptInput))
        return self._again(invoice)


class ReceivedViewSet(HrViewSet):
    """Payments received for invoices."""

    required = {
        "list": ("books.view", "receipt.manage", "invoice.manage"),
        "undo": "voucher.approve",
    }
    search = ["invoice__party__name", "invoice__number", "reference", "entry__code"]
    filters = {"invoice": "invoice__public_id", "party": "invoice__party__public_id"}
    sortable = {"day": "received_on", "amount": "amount"}

    def get_queryset(self):
        return Receipt.objects.select_related("invoice__party", "ledger", "by_user", "entry")

    def list(self, request):
        return self.many(self.get_queryset(), a.ReceivedSerializer)

    @action(detail=True, methods=["post"])
    def undo(self, request, public_id):
        why = self.valid(a.WhyInput)["note"]
        found = trade.undo_receipt(self.one(), actor=request.membership, note=why)
        return self.out(a.ReceivedSerializer, self.get_queryset().get(pk=found.pk))


class FeeViewSet(SummaryMixin, HrViewSet):
    """What students paid for courses, and taking it into the books."""

    required = {
        **dict.fromkeys(("list", "summary"), ("books.view", "receipt.manage")),
        "post_fees": "receipt.manage",
        "undo": "voucher.approve",
    }
    search = ["enrollment__student__user__full_name", "enrollment__course__title", "reference"]
    sortable = {"paid": "paid_at", "amount": "amount"}

    def states(self):
        return trade.fee_states(self.request.academy)

    def get_queryset(self):
        return trade.student_payments(self.request.academy).select_related(
            "enrollment__student__user", "enrollment__course"
        )

    def list(self, request):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        began = trade._start_of(services.books_of(request.academy).starts_on, request.academy)
        found = a.FeeSerializer(page, many=True, context={"began": began}).data
        return self.get_paginated_response(found)

    @action(detail=False, methods=["post"], url_path="post")
    def post_fees(self, request):
        data = self.valid(a.FeesInput)
        return Response(exact(trade.post_fees(request.academy, actor=request.membership, **data)))

    @action(detail=True, methods=["post"])
    def undo(self, request, public_id):
        why = self.valid(a.WhyInput)["note"]
        trade.undo_fee(self.one(), actor=request.membership, note=why)
        return Response(status=204)


# --- GST ---------------------------
class TaxCodeViewSet(ChartViewSet):
    model, serializer = TaxCode, a.TaxCodeSerializer
    required = {**ChartViewSet.required, "list": (*PICK, "gst.manage")}
    search = ["name"]
    filters = {"id": "public_id"}

    def get_queryset(self):
        rows = TaxCode.objects.all()
        if self.request.query_params.get("active"):
            rows = rows.filter(is_active=True)
        return rows

    def list(self, request):
        return self.many(self.get_queryset(), a.TaxCodeSerializer)

    def save(self, item):
        return gst.save_code(item, actor=self.request.membership)

    def destroy(self, request, public_id):
        gst.delete_code(self.one(), actor=request.membership)
        return Response(status=204)


def gst_span(request) -> tuple[date, date]:
    """?from= and ?to=, the first and last day of a GST period. This month when left out."""
    first, last = asked(request, "from", None), asked(request, "to", None)
    if not first or not last:
        found = gst.overview(request.academy)
        if not found["is_on"]:
            raise NotFound
        first, last = found["first"], found["last"]
    if first > last or (last - first).days > 366:
        raise ValidationError({"to": ["Choose one year at most."]})
    return first, last


class GstView(APIView):
    """One month or quarter, with what GSTR-3B asks for. ?on= is any day in it."""

    required = {"get": ("books.view", "gst.manage")}

    def get(self, request):
        found = gst.overview(request.academy, asked(request, "on", None))
        if done := found.get("return"):
            found["return"] = a.GstReturnSerializer(done).data
        if found["is_on"]:
            found["posted_without"] = trade.without_gst(request.academy)
            found["payable"] = gst.payable()
        return Response(exact(found))


class GstSalesView(APIView):
    """What GSTR-1 asks for, besides the list of invoices."""

    required = {"get": ("books.view", "gst.manage")}

    def get(self, request):
        first, last = gst_span(request)
        tables = {
            "small": gst.small_sales(first, last), "hsn": gst.by_hsn(first, last),
            "documents": gst.documents(first, last),
        }  # fmt: skip
        which = request.query_params.get("file")
        if which == "small":
            rows = [(r["place"], r["place_name"], r["rate"], *(r[n] for n in gst.AMOUNTS))
                    for r in tables["small"]]  # fmt: skip
            head = ["State code", "Place of supply", "Rate", "Taxable", "CGST", "SGST", "IGST"]
            return as_file(request, f"gstr1-b2cs-{first}-{last}", head, rows)
        if which == "hsn":
            rows = [("B2B" if r["business"] else "B2C", r["hsn"], r["units"], r["rate"],
                     *(r[n] for n in gst.AMOUNTS)) for r in tables["hsn"]]  # fmt: skip
            head = ["Buyers", "HSN", "Quantity", "Rate", "Taxable", "CGST", "SGST", "IGST"]
            return as_file(request, f"gstr1-hsn-{first}-{last}", head, rows)
        return Response(exact({"first": first, "last": last, **tables}))


class TaxLineViewSet(SummaryMixin, HrViewSet):
    """Every document that a return counts, one row for each rate."""

    required = dict.fromkeys(("list", "summary"), ("books.view", "gst.manage"))
    search = ["number", "name", "gstin"]
    filters = {"side": "side"}
    sortable = {"day": "day", "taxable": "taxable"}

    def states(self):
        if self.request.query_params.get("side") == "purchase":
            return {
                "claimed": Q(is_claimed=True) & ~Q(month=None), "held": Q(month=None),
                "not_claimed": Q(is_claimed=False), "reverse": Q(is_reverse=True),
            }  # fmt: skip
        return gst.GROUPS

    def get_queryset(self):
        first, last = gst_span(self.request)
        # What is held back belongs to no month, so it is always shown.
        when = Q(month__range=(first, last)) | Q(month=None)
        return TaxLine.objects.filter(when, is_undone=False).select_related("bill", "entry")

    def list(self, request):
        if not wants_file(request):
            return self.many(self.get_queryset(), a.TaxLineSerializer)
        rows = self.filter_queryset(self.get_queryset()).order_by("day", "id")
        lines = (
            (x.gstin, x.name, x.number, x.day, x.document_total, x.place, x.get_place_display(),
             "Y" if x.is_reverse else "N", x.get_kind_display(), x.rate, x.hsn, x.taxable, x.cgst,
             x.sgst, x.igst, "Y" if x.is_claimed else "N")
            for x in rows.iterator(chunk_size=500)
        )  # fmt: skip
        head = ["GSTIN", "Name", "Number", "Date", "Total", "State code", "Place of supply",
                "Reverse charge", "Kind", "Rate", "HSN", "Taxable", "CGST", "SGST", "IGST",
                "Claimed"]  # fmt: skip
        side = request.query_params.get("side") or "all"
        first, last = gst_span(request)
        return as_file(request, f"gst-{side}-{first}-{last}", head, lines)


class GstReturnViewSet(HrViewSet):
    required = {
        "list": ("books.view", "gst.manage"),
        **dict.fromkeys(("create", "filed", "reopen"), "gst.manage"),
    }

    def get_queryset(self):
        return GstReturn.objects.select_related("entry", "by_user", "academy")

    def list(self, request):
        return self.many(self.get_queryset(), a.GstReturnSerializer)

    def create(self, request):
        first = self.valid(a.SettleInput)["first"]
        done = gst.settle(request.academy, first, actor=request.membership)
        return self.out(a.GstReturnSerializer, done, 201)

    @action(detail=True, methods=["post"])
    def filed(self, request, public_id):
        done = gst.mark_filed(self.one(), actor=request.membership, **self.valid(a.FiledInput))
        return self.out(a.GstReturnSerializer, done)

    @action(detail=True, methods=["post"])
    def reopen(self, request, public_id):
        why = self.valid(a.WhyInput)["note"]
        gst.reopen(self.one(), actor=request.membership, note=why)
        return Response(status=204)


# --- bank statements ---------------------------
READ_BANK = ("books.view", "bank.match")


class BankSummaryView(APIView):
    """Whether the books and the bank agree, for ?ledger= and until ?until=."""

    required = {"get": READ_BANK}

    def get(self, request):
        ledger = bank_of(request)
        typed = request.query_params.get("bank")
        if typed:
            typed = serializers.DecimalField(14, 2).run_validation(typed)
        found = bank.summary(ledger, asked(request, "until", None), typed or None)
        info = {"id": str(ledger.public_id), "name": ledger.name,
                "account_number": ledger.account_number}  # fmt: skip
        return Response(exact({"ledger": info, **found}))


def bank_of(request) -> Ledger:
    asked_id = request.query_params.get("ledger")
    found = Ledger.objects.filter(
        public_id=serializers.UUIDField().run_validation(asked_id), money="bank"
    ).first()
    if found is None:
        raise NotFound
    return found


class BankStatementViewSet(HrViewSet):
    parser_classes = [MultiPartParser, FormParser]
    required = {
        "list": READ_BANK,
        **dict.fromkeys(("look", "create", "destroy"), "bank.match"),
    }
    filters = {"ledger": "ledger__public_id"}

    def get_queryset(self):
        return BankStatement.objects.select_related("by_user", "ledger")

    def list(self, request):
        return self.many(self.get_queryset(), a.BankStatementSerializer)

    @action(detail=False, methods=["post"])
    def look(self, request):
        """What a file would give, without keeping anything."""
        data = self.valid(a.StatementInput)
        file = data["file"]
        if file.size > MAX_BYTES:
            raise ValidationError({"file": ["This file is too big. Choose a shorter time."]})
        seen = bank.look(
            data["ledger"], file.name, file.read(), data.get("head"), data.get("columns")
        )
        found = seen.pop("found")
        rows = found.rows
        return Response(exact({
            **seen, "count": len(rows), "skipped": found.skipped,
            "first": rows[0].day if rows else None, "last": rows[-1].day if rows else None,
            "money_in": sum((r.amount for r in rows if r.amount > 0), services.ZERO),
            "money_out": -sum((r.amount for r in rows if r.amount < 0), services.ZERO),
            "closing": rows[-1].balance if rows else None,
            "wrong_on": rows[found.wrong_at].day if found.wrong_at else None,
        }))  # fmt: skip

    def create(self, request):
        data = self.valid(a.StatementImport)
        file = data["file"]
        if file.size > MAX_BYTES:
            raise ValidationError({"file": ["This file is too big. Choose a shorter time."]})
        made, matched = bank.import_file(
            data["ledger"], file.name, file.read(), actor=request.membership, head=data["head"],
            columns=data["columns"],
        )  # fmt: skip
        found = a.BankStatementSerializer(made).data
        return Response({**found, "matched": matched}, status=201)

    def destroy(self, request, public_id):
        bank.delete_statement(self.one(), actor=request.membership)
        return Response(status=204)


class BankLineViewSet(SummaryMixin, HrViewSet):
    """The rows of the bank."""

    required = {
        **dict.fromkeys(("list", "summary"), READ_BANK),
        **dict.fromkeys(("suggest", "auto", "voucher", "receive", "pay"), "bank.match"),
    }
    search = ["text", "reference"]
    filters = {"ledger": "ledger__public_id", "statement": "statement__public_id"}
    sortable = {"day": "day", "amount": "amount"}

    def states(self):
        return {"open": Q(match=None), "matched": ~Q(match=None)}

    def get_queryset(self):
        return BankLine.objects.select_related("ledger__academy", "voucher")

    def list(self, request):
        rows = self.get_queryset().select_related("match__by_user")
        return self.many(rows.prefetch_related("match__books__line__entry"), a.BankLineSerializer)

    def _again(self, row) -> Response:
        return self.out(a.BankLineSerializer, self.get_queryset().get(pk=row.pk))

    @action(detail=True, methods=["get"])
    def suggest(self, request, public_id):
        found = bank.suggest(self.one())
        return Response({
            "lines": a.BookLineSerializer(found["lines"], many=True).data,
            "invoices": [
                {"id": str(x.public_id), "number": x.number, "party": x.party.name, "day": x.day}
                for x in found["invoices"]
            ] if can(request, "receipt.manage") else [],
            "payouts": [
                {"id": str(x.public_id), "payee": x.payee, "about": x.about}
                for x in found["payouts"]
            ] if can(request, "payout.pay") else [],
        })  # fmt: skip

    @action(detail=False, methods=["post"])
    def auto(self, request):
        matched = bank.auto(bank_of(request), actor=request.membership)
        return Response({"matched": matched})

    @action(detail=True, methods=["post"])
    def voucher(self, request, public_id):
        self.need("voucher.create")
        row, data = self.one(), self.valid(a.FromBankInput)
        made = bank.make_voucher(row, data["ledger"], data["note"], actor=request.membership)
        return Response({"voucher": str(made.public_id)}, status=201)

    @action(detail=True, methods=["post"])
    def receive(self, request, public_id):
        self.need("receipt.manage")
        row = self.one()
        bank.receive(row, self.valid(a.InvoicePick)["invoice"], actor=request.membership)
        return self._again(row)

    @action(detail=True, methods=["post"])
    def pay(self, request, public_id):
        self.need("payout.pay")
        row = self.one()
        bank.pay(row, self.valid(a.PayoutPick)["payout"], actor=request.membership)
        return self._again(row)


class BookLineViewSet(SummaryMixin, HrViewSet):
    """Lines of a bank account that the bank has not shown."""

    required = dict.fromkeys(("list", "summary"), READ_BANK)
    search = ["entry__note", "entry__code", "entry__reference"]
    sortable = {"day": "entry__date"}

    def states(self):
        first = BankLine.objects.filter(ledger=bank_of(self.request)).aggregate(d=Min("day"))["d"]
        first = first or services.today(self.request.academy)
        return {"recent": Q(entry__date__gte=first), "older": Q(entry__date__lt=first)}

    def get_queryset(self):
        rows = bank.unfound(bank_of(self.request)).exclude(entry__type="opening")
        return rows.select_related("entry").order_by("-entry__date", "-id")

    def list(self, request):
        return self.many(self.get_queryset(), a.BookLineSerializer)


class BankMatchViewSet(HrViewSet):
    required = {"create": "bank.match", "destroy": "bank.match"}

    def get_queryset(self):
        return BankMatch.objects.select_related("ledger")

    def create(self, request):
        data = self.valid(a.MatchInput)
        found = bank.match(data["ledger"], data["bank"], data["books"], actor=request.membership)
        return Response({"id": str(found.public_id)}, status=201)

    def destroy(self, request, public_id):
        bank.unmatch(self.one(), actor=request.membership)
        return Response(status=204)


class BankCheckViewSet(HrViewSet):
    required = {"list": READ_BANK, "create": "bank.match", "open": "bank.match"}
    filters = {"ledger": "ledger__public_id"}

    def get_queryset(self):
        return BankCheck.objects.select_related("ledger", "by_user", "academy")

    def list(self, request):
        return self.many(self.get_queryset(), a.BankCheckSerializer)

    def create(self, request):
        data = self.valid(a.CheckInput)
        check = bank.finish(bank_of(request), actor=request.membership, **data)
        return self.out(a.BankCheckSerializer, check, 201)

    @action(detail=True, methods=["post"])
    def open(self, request, public_id):
        why = self.valid(a.WhyInput)["note"]
        bank.open_check(self.one(), actor=request.membership, note=why)
        return Response(status=204)
