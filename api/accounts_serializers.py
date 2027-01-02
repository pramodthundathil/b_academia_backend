"""The academy's own books: ledgers, vouchers, entries and the payments HR asks for."""

from decimal import Decimal

from rest_framework import serializers

from api.hr_serializers import ReceiptSerializer, TrailField, payout_of, reason
from api.serializers import IdMixin, TenantField
from common.gst import OUTSIDE_INDIA, STATE_NAMES, gstin_format
from courses import files
from enrollments.models import Payment
from hr.models import PayMethod, bank_format
from ledger import gst, trade
from ledger.bank_files import HEAD_WITHIN, MAX_COLUMNS, PARTS
from ledger.models import (
    BankCheck,
    BankLine,
    BankStatement,
    Bill,
    BillFile,
    Books,
    Group,
    GstReturn,
    JournalEntry,
    JournalLine,
    Ledger,
    Party,
    Payout,
    Receipt,
    TaxCode,
    TaxLine,
    Voucher,
    VoucherFile,
    Year,
)
from ledger.services import PREFIX
from rbac.models import Membership

CENT = Decimal("0.01")
STATES = [{"value": k, "label": v} for k, v in STATE_NAMES.items()]
HSN = r"^(\d{4}|\d{6}|\d{8})$"
MAX_LINES = 100


def money(**kwargs) -> serializers.DecimalField:
    return serializers.DecimalField(14, 2, **{"min_value": Decimal(0), **kwargs})


class WhyInput(serializers.Serializer):
    note = reason(required=True, allow_blank=False)


# --- settings and years ---------------------------
class BooksSerializer(serializers.ModelSerializer):
    year_month = serializers.IntegerField(min_value=1, max_value=12)
    pan = serializers.RegexField(r"^[A-Z]{5}\d{4}[A-Z]$", allow_blank=True)
    prefixes = serializers.DictField(
        child=serializers.RegexField(r"^[A-Z0-9-]{1,10}$", allow_blank=True)
    )
    sac = serializers.RegexField(HSN, allow_blank=True)

    class Meta:
        model = Books
        fields = [
            "starts_on", "year_month", "locked_until", "pan", "two_people", "prefixes", "gst_from",
            "gst_months", "sac",
        ]  # fmt: skip
        read_only_fields = ["locked_until"]

    def validate_gst_months(self, value: int) -> int:
        if value not in (1, 3):
            raise serializers.ValidationError("A return covers one month or three.")
        return value

    def validate_prefixes(self, given: dict) -> dict:
        if set(given) - set(PREFIX):
            raise serializers.ValidationError("There is no such kind of entry.")
        used = [given.get(t) or p for t, p in PREFIX.items()]
        if len(set(used)) < len(used):
            raise serializers.ValidationError("Each kind of entry needs a prefix of its own.")
        return {t: p for t, p in given.items() if p}

    def to_representation(self, books) -> dict:
        data = super().to_representation(books)
        return {**data, "prefixes": {**PREFIX, **books.prefixes}, "state": books.academy.state,
                "gstin": books.academy.gstin, "states": STATES}  # fmt: skip


class LockInput(serializers.Serializer):
    until = serializers.DateField(allow_null=True)
    note = reason()


class YearSerializer(IdMixin, serializers.ModelSerializer):
    label = serializers.CharField()
    closed_by = serializers.CharField(source="closed_by.full_name", default="")

    class Meta:
        model = Year
        fields = ["id", "label", "first", "last", "closed_at", "closed_by"]


# --- the chart ---------------------------
class GroupSerializer(IdMixin, serializers.ModelSerializer):
    kind_label = serializers.CharField(source="get_kind_display", read_only=True)
    parent = TenantField(Group, required=False, allow_null=True)
    parent_name = serializers.CharField(source="parent.name", read_only=True, default="")
    ledgers = serializers.IntegerField(source="used", read_only=True, default=0)

    class Meta:
        model = Group
        fields = ["id", "name", "kind", "kind_label", "parent", "parent_name", "order", "ledgers"]


BANK_FIELDS = ["bank_name", "branch", "account_number", "ifsc"]


class LedgerSerializer(IdMixin, serializers.ModelSerializer):
    group = TenantField(Group)
    group_name = serializers.CharField(source="group.name", read_only=True)
    kind = serializers.CharField(source="group.kind", read_only=True)
    kind_label = serializers.CharField(source="group.get_kind_display", read_only=True)
    is_fixed = serializers.SerializerMethodField()
    ifsc = serializers.RegexField(r"^[A-Z]{4}0[A-Z0-9]{6}$", required=False, allow_blank=True)
    # Debit less credit. Left out for those who may only choose a ledger.
    balance = serializers.SerializerMethodField()

    class Meta:
        model = Ledger
        fields = [
            "id", "code", "name", "group", "group_name", "kind", "kind_label", "money",
            "description", "is_active", "is_fixed", "balance", "bank_name", "branch",
            "account_number", "ifsc",
        ]  # fmt: skip

    def to_representation(self, ledger) -> dict:
        data = super().to_representation(ledger)
        if data["balance"] is None:  # only choosing one: no account numbers either
            for name in BANK_FIELDS:
                del data[name]
        return data

    def validate_account_number(self, value: str) -> str:
        if value:
            bank_format(value)
        return value

    def get_is_fixed(self, obj) -> bool:
        return bool(obj.key)

    def get_balance(self, obj) -> str | None:
        found = getattr(obj, "balance", None)
        return None if found is None else str(found)


class WholeLine(serializers.Serializer):
    """A line is always complete, also when only a part of its voucher or bill is sent."""

    def run_validation(self, data=serializers.empty):
        if self.parent is None:
            return super().run_validation(data)
        alone = type(self)(data=data)
        alone.is_valid(raise_exception=True)
        return dict(alone.validated_data)


class OpeningLine(WholeLine):
    ledger = serializers.UUIDField()
    debit = money(default=Decimal(0))
    credit = money(default=Decimal(0))

    def validate(self, data):
        if data["debit"] and data["credit"]:
            raise serializers.ValidationError({"credit": "Fill in only one side."})
        return data


class OpeningInput(serializers.Serializer):
    lines = OpeningLine(many=True, max_length=1000)


# --- vouchers ---------------------------
class LineInput(OpeningLine):
    detail = serializers.CharField(max_length=160, required=False, allow_blank=True, default="")

    def validate(self, data):
        data = super().validate(data)
        if not data["debit"] and not data["credit"]:
            raise serializers.ValidationError({"debit": "Fill in an amount."})
        return data


class VoucherInput(serializers.Serializer):
    type = serializers.ChoiceField(Voucher.TYPES)
    day = serializers.DateField()
    note = serializers.CharField(max_length=300)
    reference = serializers.CharField(max_length=120, required=False, allow_blank=True)
    lines = LineInput(many=True, max_length=MAX_LINES)
    once = serializers.UUIDField(required=False)


class FileInput(serializers.Serializer):
    file = serializers.FileField()


class LineSerializer(serializers.Serializer):
    ledger = serializers.UUIDField(source="ledger.public_id")
    code = serializers.CharField(source="ledger.code")
    name = serializers.CharField(source="ledger.name")
    debit = money()
    credit = money()
    detail = serializers.CharField()


class VoucherFileSerializer(IdMixin, serializers.ModelSerializer):
    link = serializers.SerializerMethodField()

    class Meta:
        model = VoucherFile
        fields = ["id", "file_name", "size", "link"]

    def get_link(self, obj) -> str:
        return files.link_for(obj, self.context["membership"])


class VoucherRow(IdMixin, serializers.ModelSerializer):
    type_label = serializers.CharField(source="get_type_display")
    status_label = serializers.CharField(source="get_status_display")
    number = serializers.CharField(source="entry.code", default="")
    by = serializers.CharField(source="by_user.full_name", default="")
    approval = TrailField()

    class Meta:
        model = Voucher
        fields = [
            "id", "type", "type_label", "day", "number", "reference", "note", "total", "status",
            "status_label", "decision_note", "by", "created_at", "approval",
        ]  # fmt: skip


class VoucherSerializer(VoucherRow):
    lines = LineSerializer(many=True)
    files = VoucherFileSerializer(many=True)
    corrects = serializers.UUIDField(source="corrects.public_id", default=None)
    is_own = serializers.SerializerMethodField()

    class Meta(VoucherRow.Meta):
        fields = [*VoucherRow.Meta.fields, "lines", "files", "corrects", "is_own"]

    def get_is_own(self, obj) -> bool:
        return obj.by_user_id == self.context["membership"].user_id


# --- what is posted ---------------------------
class EntrySerializer(IdMixin, serializers.ModelSerializer):
    type_label = serializers.CharField(source="get_type_display")
    by = serializers.CharField(source="by_user.full_name", default="")
    total = money()
    lines = LineSerializer(many=True)
    voucher = serializers.UUIDField(source="voucher.public_id", default=None)
    reverses = serializers.CharField(source="reverses.code", default="")
    reversed_by = serializers.CharField(source="reversed_by.code", default="")
    bill = serializers.SerializerMethodField()

    class Meta:
        model = JournalEntry
        fields = [
            "id", "code", "type", "type_label", "date", "note", "reference", "total", "by",
            "lines", "voucher", "bill", "reverses", "reversed_by", "created_at",
        ]  # fmt: skip

    def get_bill(self, obj) -> dict | None:
        """The bill or invoice that it posts, or that was paid with it."""
        found = getattr(obj, "bill", None)
        if found is None and (receipt := getattr(obj, "receipt", None)):
            found = receipt.invoice
        return {"id": str(found.public_id), "kind": found.kind} if found else None


class StatementLine(IdMixin, serializers.ModelSerializer):
    entry = serializers.UUIDField(source="entry.public_id")
    date = serializers.DateField(source="entry.date")
    code = serializers.CharField(source="entry.code")
    note = serializers.CharField(source="entry.note")
    type_label = serializers.CharField(source="entry.get_type_display")
    balance = serializers.SerializerMethodField()

    class Meta:
        model = JournalLine
        fields = [
            "id", "entry", "date", "code", "type_label", "note", "detail", "debit", "credit",
            "balance",
        ]  # fmt: skip

    def get_balance(self, obj) -> str:
        return str(self.context["before"] + obj.moved)


# --- payments ---------------------------
class PayoutSerializer(IdMixin, serializers.ModelSerializer):
    kind_label = serializers.CharField(source="get_kind_display")
    status_label = serializers.CharField(source="get_status_display")
    asked_by = serializers.CharField(source="asked_by.full_name", default="")
    paid_by = serializers.CharField(source="paid_by.full_name", default="")
    paid_from = serializers.CharField(source="paid_from.name", default="")
    approval = TrailField()

    class Meta:
        model = Payout
        fields = [
            "id", "kind", "kind_label", "payee", "about", "amount", "status", "status_label",
            "asked_by", "created_at", "decision_note", "paid_on", "paid_from", "reference",
            "paid_by", "source_id", "approval",
        ]  # fmt: skip


class PayInput(serializers.Serializer):
    paid_on = serializers.DateField()
    ledger = TenantField(Ledger)
    method = serializers.ChoiceField(PayMethod.choices)
    reference = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")


class PayoutDetail(PayoutSerializer):
    """All that Accounts needs to know about one payment, without opening HR."""

    facts = serializers.ListField(source="found.facts")
    receipts = serializers.SerializerMethodField()
    entries = EntrySerializer(many=True)
    can = serializers.SerializerMethodField()

    class Meta(PayoutSerializer.Meta):
        fields = [*PayoutSerializer.Meta.fields, "facts", "receipts", "entries", "can"]

    def get_receipts(self, obj) -> list:
        context = {**self.context, "is_asked": True}
        return ReceiptSerializer(obj.found["receipts"], many=True, context=context).data

    def get_can(self, obj) -> dict:
        obj.payout = obj
        found = payout_of(obj, self.context["membership"])
        return {"ask_again": found["can_ask_again"], "take_back": found["can_take_back"]}


# --- vendors, customers, bills and invoices ---------------------------
class PartySerializer(IdMixin, serializers.ModelSerializer):
    gstin = serializers.CharField(
        max_length=15, required=False, allow_blank=True, validators=[gstin_format]
    )
    pan = serializers.RegexField(r"^[A-Z]{5}\d{4}[A-Z]$", required=False, allow_blank=True)
    terms = serializers.IntegerField(min_value=0, max_value=365, required=False)
    member = TenantField(Membership, required=False, allow_null=True)
    left = serializers.SerializerMethodField()

    class Meta:
        model = Party
        fields = [
            "id", "kind", "name", "phone", "email", "address", "gstin", "state", "pan", "terms",
            "note",
            "member", "is_active", "left",
        ]  # fmt: skip
        read_only_fields = ["kind"]
        validators = []  # the name is checked by the service, within one academy

    def validate_gstin(self, value: str) -> str:
        if value and value[:2] not in STATE_NAMES:
            raise serializers.ValidationError("The first two digits are not a state.")
        return value

    def validate_member(self, member):
        if member and member.role.base_type != "student":
            raise serializers.ValidationError("Choose a student.")
        return member

    def get_left(self, obj) -> str | None:
        """What is still to be paid, when the list worked it out."""
        found = getattr(obj, "left", None)
        return None if found is None else str(found)


class BillLineInput(WholeLine):
    ledger = serializers.UUIDField()
    detail = serializers.CharField(max_length=160)
    quantity = money(default=Decimal(1), min_value=CENT)
    rate = money(min_value=CENT)
    tax = TenantField(TaxCode, required=False, allow_null=True)
    hsn = serializers.RegexField(HSN, required=False, allow_blank=True)
    claim = serializers.BooleanField(required=False)


class BillInput(serializers.Serializer):
    party = TenantField(Party)
    number = serializers.CharField(max_length=60, required=False, allow_blank=True)
    day = serializers.DateField()
    due_on = serializers.DateField()
    note = serializers.CharField(max_length=300, required=False, allow_blank=True)
    place = serializers.ChoiceField(
        [x for x in STATE_NAMES.items() if x[0] != OUTSIDE_INDIA], required=False, allow_blank=True
    )
    inclusive = serializers.BooleanField(required=False)
    reverse_charge = serializers.BooleanField(required=False)
    round_off = money(required=False, min_value=Decimal("-9.99"), max_value=Decimal("9.99"))
    lines = BillLineInput(many=True, max_length=MAX_LINES)
    once = serializers.UUIDField(required=False)


class AmountInput(serializers.Serializer):
    amount = money(min_value=CENT)


class BillFileSerializer(VoucherFileSerializer):
    class Meta(VoucherFileSerializer.Meta):
        model = BillFile


class BillRow(IdMixin, serializers.ModelSerializer):
    party = serializers.UUIDField(source="party.public_id")
    party_name = serializers.CharField(source="party.name")
    status_label = serializers.SerializerMethodField()
    left = money()
    by = serializers.CharField(source="by_user.full_name", default="")
    approval = TrailField()
    payout = serializers.SerializerMethodField()

    class Meta:
        model = Bill
        fields = [
            "id", "kind", "party", "party_name", "number", "day", "due_on", "note", "total",
            "paid", "left", "status", "status_label", "decision_note", "by", "created_at",
            "approval", "payout",
        ]  # fmt: skip

    def get_status_label(self, obj) -> str:
        if obj.status != Bill.Status.POSTED:
            return obj.get_status_display()
        if obj.paid >= obj.total:
            return "Paid"
        return "Partly paid" if obj.paid else "To pay" if obj.kind == "bill" else "Issued"

    def get_payout(self, obj) -> dict | None:
        return payout_of(obj, self.context["membership"])


class BillSerializer(BillRow):
    lines = serializers.SerializerMethodField()
    files = BillFileSerializer(many=True)
    parties = serializers.SerializerMethodField()
    party_state = serializers.SerializerMethodField()
    tax_lines = serializers.SerializerMethodField()
    credit = serializers.SerializerMethodField()
    entry = serializers.UUIDField(source="entry.public_id", default=None)

    class Meta(BillRow.Meta):
        fields = [
            *BillRow.Meta.fields, "lines", "files", "parties", "party_state", "entry", "place",
            "inclusive", "reverse_charge", "taxable", "cgst", "sgst", "igst", "round_off",
            "tax_lines", "credit",
        ]  # fmt: skip

    def get_lines(self, obj) -> list:
        return [
            {
                "ledger": str(x.ledger.public_id), "name": x.ledger.name, "detail": x.detail,
                "quantity": str(x.quantity), "rate": str(x.rate), "amount": str(x.amount),
                "tax": str(x.tax.public_id) if x.tax else None, "tax_name": str(x.tax or ""),
                "tax_rate": str(x.tax.rate) if x.tax else "0", "hsn": x.hsn, "claim": x.claim,
                **{n: str(getattr(x, n)) for n in gst.AMOUNTS},
            }
            for x in obj.lines.all()
        ]  # fmt: skip

    def get_parties(self, obj) -> dict:
        """As they were when it was posted, or as they are now."""
        return obj.printed or trade.printed(obj)

    def get_party_state(self, obj) -> str:
        return obj.party.gstin[:2] or obj.party.state

    def get_tax_lines(self, obj) -> list:
        """The sum for each rate, as a tax invoice shows it."""
        found: dict = {}
        for x in obj.lines.all():
            if x.tax:
                row = found.setdefault(x.tax.rate, dict.fromkeys(gst.AMOUNTS, Decimal(0)))
                for n in gst.AMOUNTS:
                    row[n] += getattr(x, n)
        return [
            {"rate": str(rate), **{n: str(v) for n, v in row.items()}}
            for rate, row in sorted(found.items())
        ]

    def get_credit(self, obj) -> dict | None:
        """Of a vendor's bill: the GST that is claimed back, and in which month."""
        rows = [x for x in obj.tax_lines.all() if x.is_claimed and not x.is_undone]
        if not rows:
            return None
        tax = sum(x.cgst + x.sgst + x.igst for x in rows)
        return {"amount": str(tax), "month": rows[0].month, "held": rows[0].month is None}


# --- money received ---------------------------
class ReceiptInput(serializers.Serializer):
    amount = money(min_value=CENT)
    received_on = serializers.DateField()
    ledger = TenantField(Ledger)
    reference = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    once = serializers.UUIDField(required=False)


class ReceivedSerializer(IdMixin, serializers.ModelSerializer):
    number = serializers.CharField(source="entry.code", default="")
    invoice = serializers.UUIDField(source="invoice.public_id")
    invoice_number = serializers.CharField(source="invoice.number")
    party_name = serializers.CharField(source="invoice.party.name")
    into = serializers.CharField(source="ledger.name")
    by = serializers.CharField(source="by_user.full_name", default="")
    entry = serializers.UUIDField(source="entry.public_id", default=None)

    class Meta:
        model = Receipt
        fields = [
            "id", "number", "invoice", "invoice_number", "party_name", "amount", "received_on",
            "into", "reference", "undone_note", "by", "entry",
        ]  # fmt: skip


class FeeSerializer(IdMixin, serializers.ModelSerializer):
    """A student's payment for a course. It is only read here."""

    student = serializers.CharField(source="enrollment.student.user.full_name")
    course = serializers.SerializerMethodField()
    method_label = serializers.CharField(source="get_method_display")
    in_books = serializers.BooleanField()
    is_before = serializers.SerializerMethodField()

    class Meta:
        model = Payment
        fields = [
            "id", "student", "course", "amount", "method_label", "reference", "paid_at",
            "in_books", "is_before",
        ]  # fmt: skip

    def get_course(self, obj) -> str:
        return trade.course_of(obj)

    def get_is_before(self, obj) -> bool:
        return not obj.in_books and obj.paid_at < self.context["began"]


class FeesInput(serializers.Serializer):
    until = serializers.DateField()
    bank = TenantField(Ledger)
    cash = TenantField(Ledger)
    income = TenantField(Ledger)
    tax = TenantField(TaxCode, required=False, allow_null=True)


# --- GST ---------------------------
class TaxCodeSerializer(IdMixin, serializers.ModelSerializer):
    kind_label = serializers.CharField(source="get_kind_display", read_only=True)
    rate = serializers.DecimalField(5, 2, min_value=Decimal(0), required=False)

    class Meta:
        model = TaxCode
        fields = ["id", "name", "kind", "kind_label", "rate", "first", "last", "is_active"]


class TaxLineSerializer(IdMixin, serializers.ModelSerializer):
    place_name = serializers.CharField(source="get_place_display")
    kind_label = serializers.CharField(source="get_kind_display")
    total = money(source="document_total")
    bill = serializers.UUIDField(source="bill.public_id", default=None)
    entry = serializers.UUIDField(source="entry.public_id")

    class Meta:
        model = TaxLine
        fields = [
            "id", "day", "month", "number", "name", "gstin", "place_name", "is_inter", "is_reverse",
            "is_claimed", "kind", "kind_label", "rate", "hsn", "taxable", "cgst", "sgst", "igst",
            "total", "bill", "entry",
        ]  # fmt: skip


class GstReturnSerializer(IdMixin, serializers.ModelSerializer):
    title = serializers.CharField(source="__str__")
    entry = serializers.UUIDField(source="entry.public_id", default=None)
    by = serializers.CharField(source="by_user.full_name", default="")

    class Meta:
        model = GstReturn
        fields = [
            "id", "title", "first", "last", "to_pay", "filed_on", "reference", "entry", "by",
            "created_at",
        ]  # fmt: skip


class SettleInput(serializers.Serializer):
    first = serializers.DateField()


class FiledInput(serializers.Serializer):
    filed_on = serializers.DateField()
    reference = serializers.CharField(max_length=30, required=False, allow_blank=True, default="")


class HoldInput(serializers.Serializer):
    held = serializers.BooleanField()


# --- bank statements ---------------------------
class ColumnsField(serializers.JSONField):
    """Which column of the file is what, such as {"day": 0}."""

    def to_internal_value(self, data):
        found = super().to_internal_value(data)
        if not isinstance(found, dict) or any(
            k not in PARTS or not isinstance(v, int) or isinstance(v, bool)
            or not 0 <= v < MAX_COLUMNS
            for k, v in found.items()
        ):  # fmt: skip
            raise serializers.ValidationError("Choose the columns again.")
        return found


class StatementInput(serializers.Serializer):
    ledger = TenantField(Ledger)
    file = serializers.FileField()
    head = serializers.IntegerField(min_value=0, max_value=HEAD_WITHIN, required=False)
    columns = ColumnsField(required=False)


class StatementImport(StatementInput):
    head = serializers.IntegerField(min_value=0, max_value=HEAD_WITHIN)
    columns = ColumnsField()


class BankStatementSerializer(IdMixin, serializers.ModelSerializer):
    by = serializers.CharField(source="by_user.full_name", default="")

    class Meta:
        model = BankStatement
        fields = ["id", "file_name", "first", "last", "added", "known", "by", "created_at"]


class BookLineSerializer(IdMixin, serializers.ModelSerializer):
    """A posted line of a bank account."""

    entry = serializers.UUIDField(source="entry.public_id")
    date = serializers.DateField(source="entry.date")
    code = serializers.CharField(source="entry.code")
    note = serializers.CharField(source="entry.note")
    reference = serializers.CharField(source="entry.reference")
    amount = serializers.SerializerMethodField()

    class Meta:
        model = JournalLine
        fields = ["id", "entry", "date", "code", "note", "reference", "amount"]

    def get_amount(self, obj) -> str:
        return str(obj.debit - obj.credit)


class BankLineSerializer(IdMixin, serializers.ModelSerializer):
    match = serializers.SerializerMethodField()
    voucher = serializers.SerializerMethodField()

    class Meta:
        model = BankLine
        fields = ["id", "day", "text", "reference", "amount", "balance", "match", "voucher"]

    def get_match(self, obj) -> dict | None:
        m = obj.match
        if m is None:
            return None
        lines = [x.line for x in m.books.all()]
        return {
            "id": str(m.public_id), "how": m.how, "how_label": m.get_how_display(),
            "entries": BookLineSerializer(lines, many=True).data,
            "by": m.by_user.full_name if m.by_user else "",
        }  # fmt: skip

    def get_voucher(self, obj) -> dict | None:
        v = obj.voucher
        if v is None or obj.match_id:
            return None
        return {"id": str(v.public_id), "status": v.status, "status_label": v.get_status_display()}


class MatchInput(serializers.Serializer):
    ledger = TenantField(Ledger)
    bank = serializers.ListField(child=serializers.UUIDField(), max_length=200)
    books = serializers.ListField(child=serializers.UUIDField(), max_length=200)


class FromBankInput(serializers.Serializer):
    ledger = TenantField(Ledger)
    note = serializers.CharField(max_length=300)


class InvoicePick(serializers.Serializer):
    invoice = TenantField(Bill)


class PayoutPick(serializers.Serializer):
    payout = TenantField(Payout)


class CheckInput(serializers.Serializer):
    until = serializers.DateField()
    bank = serializers.DecimalField(14, 2, required=False, allow_null=True)


class BankCheckSerializer(IdMixin, serializers.ModelSerializer):
    by = serializers.CharField(source="by_user.full_name", default="")

    class Meta:
        model = BankCheck
        fields = ["id", "until", "books", "bank", "waiting", "by", "created_at"]
