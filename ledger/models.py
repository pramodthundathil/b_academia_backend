"""The academy's own books, in double entry. Other parts of the product, such as HR, write here only
through `ledger.services`. The platform's books are a different thing: `accounting`."""

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q

from common.gst import STATE_NAMES
from common.models import StoredFile, TenantOwnedModel


class AccountCode(models.TextChoices):
    """Ledgers that the product itself writes to. Each academy has one of each."""

    BANK = "bank", "Bank"
    CASH = "cash", "Cash"
    SALARIES = "salaries", "Salaries"
    EMPLOYER_PF = "employer_pf", "Employer PF"
    EMPLOYER_ESI = "employer_esi", "Employer ESI"
    GRATUITY = "gratuity", "Gratuity"
    STAFF_EXPENSES = "staff_expenses", "Staff expenses"
    SALARIES_PAYABLE = "salaries_payable", "Salaries to pay"
    CLAIMS_PAYABLE = "claims_payable", "Expense claims to pay"
    PF_PAYABLE = "pf_payable", "Employee PF to pay"
    EMPLOYER_PF_PAYABLE = "employer_pf_payable", "Employer PF to pay"
    ESI_PAYABLE = "esi_payable", "Employee ESI to pay"
    EMPLOYER_ESI_PAYABLE = "employer_esi_payable", "Employer ESI to pay"
    TDS_PAYABLE = "tds_payable", "Income tax (TDS) to pay"
    PT_PAYABLE = "pt_payable", "Professional tax to pay"
    STAFF_LOANS = "staff_loans", "Loans to staff"
    STAFF_RECOVERIES = "staff_recoveries", "Recovered from staff"
    OPENING = "opening", "Opening balance difference"
    RETAINED = "retained", "Retained earnings"
    VENDORS = "vendors", "Vendors to pay"
    CUSTOMERS = "customers", "Customers to pay us"
    TUITION = "tuition", "Tuition fees"
    OUT_CGST = "out_cgst", "CGST collected"
    OUT_SGST = "out_sgst", "SGST collected"
    OUT_IGST = "out_igst", "IGST collected"
    IN_CGST = "in_cgst", "CGST to claim"
    IN_SGST = "in_sgst", "SGST to claim"
    IN_IGST = "in_igst", "IGST to claim"
    GST_REVERSE = "gst_reverse", "GST on reverse charge"
    GST_PAYABLE = "gst_payable", "GST to pay"
    ROUNDING = "rounding", "Rounding"


A = AccountCode
OUTPUT = {"cgst": A.OUT_CGST, "sgst": A.OUT_SGST, "igst": A.OUT_IGST}
INPUT = {"cgst": A.IN_CGST, "sgst": A.IN_SGST, "igst": A.IN_IGST}
GST_KEYS = [*OUTPUT.values(), *INPUT.values(), A.GST_REVERSE, A.GST_PAYABLE]
# A bill or an invoice is posted to these by itself, so its lines cannot name them.
NOT_ON_LINES = [A.VENDORS, A.CUSTOMERS, *GST_KEYS]


class Kind(models.TextChoices):
    ASSET = "asset", "Assets"
    LIABILITY = "liability", "Liabilities"
    EQUITY = "equity", "Equity and funds"
    INCOME = "income", "Income"
    EXPENSE = "expense", "Expenses"


RESULT = (Kind.INCOME, Kind.EXPENSE)  # closed at the end of each year


class EntryType(models.TextChoices):
    PAYMENT = "payment", "Payment"
    RECEIPT = "receipt", "Receipt"
    JOURNAL = "journal", "Journal"
    CONTRA = "contra", "Contra"
    OPENING = "opening", "Opening balance"
    CLOSING = "closing", "Year closing"


def user_link() -> models.ForeignKey:
    return models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )


def positive(**kwargs) -> models.DecimalField:
    return models.DecimalField(
        max_digits=14, decimal_places=2, validators=[MinValueValidator(0)], **kwargs
    )


class Books(TenantOwnedModel):
    """One academy's accounting settings. Its name, GSTIN and address are on the academy itself."""

    starts_on = models.DateField()  # nothing is posted before this day
    year_month = models.PositiveSmallIntegerField(default=4)  # financial years begin in April
    locked_until = models.DateField(null=True, blank=True)  # nothing more on or before this day
    pan = models.CharField(max_length=10, blank=True)
    # Whoever makes a voucher or asks for a payment cannot approve it.
    two_people = models.BooleanField(default=False)
    prefixes = models.JSONField(default=dict, blank=True)  # entry type: text before its number
    # Registered for GST from this day. Empty: not registered.
    gst_from = models.DateField(null=True, blank=True)
    gst_months = models.PositiveSmallIntegerField(default=1)  # a return covers 1 or 3 months
    sac = models.CharField(max_length=8, blank=True)  # the service code of course fees

    class Meta:
        constraints = [models.UniqueConstraint(fields=["academy"], name="one_books_per_academy")]

    def __str__(self):
        return "Accounting settings"


class Year(TenantOwnedModel):
    first = models.DateField()
    last = models.DateField()
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = user_link()
    numbers = models.JSONField(default=dict)  # entry type: the last number given

    class Meta:
        ordering = ["-first"]
        constraints = [
            models.UniqueConstraint(fields=["academy", "first"], name="one_year_per_first_day")
        ]

    def __str__(self):
        return self.label

    @property
    def label(self) -> str:
        if self.first.year == self.last.year:
            return str(self.first.year)
        return f"{self.first:%Y}-{self.last:%y}"


class Group(TenantOwnedModel):
    """A heading in the chart of accounts."""

    name = models.CharField(max_length=80)
    kind = models.CharField(max_length=9, choices=Kind.choices)
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.RESTRICT, related_name="children"
    )
    order = models.PositiveSmallIntegerField(default=100)

    class Meta:
        ordering = ["order", "name", "id"]
        constraints = [
            models.UniqueConstraint(fields=["academy", "name"], name="ledger_group_name_once")
        ]

    def __str__(self):
        return self.name


class Ledger(TenantOwnedModel):
    """One account. Its balance is always the sum of its posted lines."""

    class Money(models.TextChoices):
        CASH = "cash", "Cash"
        BANK = "bank", "Bank account"

    code = models.CharField(max_length=10)
    name = models.CharField(max_length=80)
    group = models.ForeignKey(Group, on_delete=models.RESTRICT, related_name="ledgers")
    key = models.CharField(max_length=20, choices=AccountCode.choices, blank=True)
    money = models.CharField(max_length=4, choices=Money.choices, blank=True)
    description = models.CharField(max_length=300, blank=True)
    # Only for a bank account.
    bank_name = models.CharField(max_length=80, blank=True)
    branch = models.CharField(max_length=80, blank=True)
    account_number = models.CharField(max_length=18, blank=True)
    ifsc = models.CharField(max_length=11, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["code", "id"]
        constraints = [
            models.UniqueConstraint(fields=["academy", "code"], name="ledger_code_once"),
            models.UniqueConstraint(fields=["academy", "name"], name="ledger_name_once"),
            models.UniqueConstraint(
                fields=["academy", "key"], condition=~Q(key=""), name="ledger_key_once"
            ),
        ]

    def __str__(self):
        return self.name


class JournalEntry(TenantOwnedModel):
    """One event in money. Never changed: a mistake is undone by an entry the other way round."""

    type = models.CharField(max_length=8, choices=EntryType.choices)
    year = models.ForeignKey(Year, on_delete=models.RESTRICT, related_name="entries")
    number = models.PositiveIntegerField()
    code = models.CharField(max_length=40)  # the number as it is printed
    date = models.DateField()
    # What it is about, such as "payroll" and that payroll's ID. Written once for each.
    source = models.CharField(max_length=40)
    source_id = models.UUIDField()
    note = models.CharField(max_length=300)
    reference = models.CharField(max_length=120, blank=True)
    reverses = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.RESTRICT, related_name="reversed_by"
    )
    by_user = user_link()

    class Meta:
        ordering = ["-date", "-id"]
        indexes = [
            models.Index(fields=["academy", "-date", "-id"]),
            models.Index(fields=["academy", "source", "source_id"]),
        ]
        constraints = [
            models.UniqueConstraint(fields=["year", "type", "number"], name="entry_number_once")
        ]

    def __str__(self):
        return self.code


class JournalLine(TenantOwnedModel):
    entry = models.ForeignKey(JournalEntry, on_delete=models.CASCADE, related_name="lines")
    ledger = models.ForeignKey(Ledger, on_delete=models.RESTRICT, related_name="lines")
    debit = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    credit = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    detail = models.CharField(max_length=160, blank=True)  # such as the kind of expense

    class Meta:
        ordering = ["id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(debit__gt=0, credit=0) | Q(credit__gt=0, debit=0),
                name="line_is_debit_or_credit",
            )
        ]

    def __str__(self):
        return f"{self.ledger_id} {self.debit or -self.credit}"


class Voucher(TenantOwnedModel):
    """What someone types. Posting it writes a journal entry, and then it is fixed."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        WAITING = "waiting", "Waiting for approval"
        RETURNED = "returned", "Sent back"
        POSTED = "posted", "Posted"
        REVERSED = "reversed", "Reversed"
        CANCELLED = "cancelled", "Cancelled"

    TYPES = [(t.value, t.label) for t in list(EntryType)[:4]]

    type = models.CharField(max_length=8, choices=TYPES)
    day = models.DateField()
    reference = models.CharField(max_length=120, blank=True)
    note = models.CharField(max_length=300)
    status = models.CharField(max_length=9, choices=Status.choices, default=Status.DRAFT)
    total = positive(default=0)
    decision_note = models.CharField(max_length=300, blank=True)
    entry = models.OneToOneField(
        JournalEntry, null=True, blank=True, on_delete=models.RESTRICT, related_name="voucher"
    )
    corrects = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="corrections"
    )
    # Chosen by the browser, so that pressing twice makes one voucher.
    once = models.UUIDField(null=True, blank=True)
    by_user = user_link()

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["academy", "status", "-created_at"])]
        constraints = [
            models.UniqueConstraint(fields=["academy", "once"], name="voucher_sent_once")
        ]

    def __str__(self):
        return f"{self.get_type_display()}: {self.note}"[:255]


class VoucherLine(TenantOwnedModel):
    voucher = models.ForeignKey(Voucher, on_delete=models.CASCADE, related_name="lines")
    ledger = models.ForeignKey(Ledger, on_delete=models.RESTRICT, related_name="+")
    debit = positive(default=0)
    credit = positive(default=0)
    detail = models.CharField(max_length=160, blank=True)

    class Meta:
        ordering = ["id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(debit__gt=0, credit=0) | Q(credit__gt=0, debit=0),
                name="voucher_line_is_debit_or_credit",
            )
        ]

    def __str__(self):
        return f"{self.ledger_id} {self.debit or -self.credit}"


class VoucherFile(StoredFile):
    FOLDER = "vouchers"

    voucher = models.ForeignKey(Voucher, on_delete=models.CASCADE, related_name="files")


class Payout(TenantOwnedModel):
    """Money that another part of the product asks Accounts to send. It is paid only once Accounts
    has approved it, and only `ledger.payouts` changes it."""

    class Kind(models.TextChoices):
        SALARY = "salary", "Salaries"
        CLAIM = "claim", "Expense claim"
        LOAN = "loan", "Advance or loan"
        SETTLEMENT = "settlement", "Final settlement"
        GRATUITY = "gratuity", "Gratuity"
        VENDOR = "vendor", "Vendor bill"

    class Status(models.TextChoices):
        WAITING = "waiting", "Waiting for approval"
        APPROVED = "approved", "To pay"
        PAID = "paid", "Paid"
        DECLINED = "declined", "Declined"
        CANCELLED = "cancelled", "Taken back"

    OPEN = [Status.WAITING, Status.APPROVED]

    kind = models.CharField(max_length=10, choices=Kind.choices)
    source_id = models.UUIDField()  # public ID of the payroll, claim, loan, employee or bill
    payee = models.CharField(max_length=150)
    about = models.CharField(max_length=300)
    amount = positive()
    status = models.CharField(max_length=9, choices=Status.choices, default=Status.WAITING)
    data = models.JSONField(default=dict, blank=True)  # what paying it needs besides the amount
    asked_by = user_link()
    decision_note = models.CharField(max_length=300, blank=True)
    paid_on = models.DateField(null=True, blank=True)
    paid_from = models.ForeignKey(
        Ledger, null=True, blank=True, on_delete=models.RESTRICT, related_name="+"
    )
    reference = models.CharField(max_length=120, blank=True)
    paid_by = user_link()

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["academy", "status", "-created_at"]),
            models.Index(fields=["academy", "source_id"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["kind", "source_id"], condition=Q(status__in=["waiting", "approved"]),
                name="one_open_payout_per_source",
            )
        ]  # fmt: skip

    def __str__(self):
        return f"{self.get_kind_display()}: {self.payee}"[:255]


# --- vendors, customers, bills and invoices ---------------------------
class Party(TenantOwnedModel):
    """Someone outside the staff whom the academy pays or who pays the academy."""

    class Kind(models.TextChoices):
        VENDOR = "vendor", "Vendor"
        CUSTOMER = "customer", "Customer"

    kind = models.CharField(max_length=8, choices=Kind.choices)
    name = models.CharField(max_length=150)
    phone = models.CharField(max_length=20, blank=True)
    email = models.EmailField(blank=True)
    address = models.CharField(max_length=300, blank=True)
    gstin = models.CharField(max_length=15, blank=True)
    # When there is no GSTIN to tell it. Empty: the same as the academy.
    state = models.CharField(max_length=2, choices=STATE_NAMES.items(), blank=True)
    pan = models.CharField(max_length=10, blank=True)
    terms = models.PositiveSmallIntegerField(default=0)  # days until a bill is due
    note = models.CharField(max_length=300, blank=True)
    # A student who is invoiced. Their name and sign-in stay where they are.
    member = models.ForeignKey(
        "rbac.Membership", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        verbose_name_plural = "parties"
        ordering = ["name", "id"]
        constraints = [
            models.UniqueConstraint(fields=["academy", "kind", "name"], name="party_name_once"),
            models.UniqueConstraint(fields=["academy", "kind", "member"], name="party_member_once"),
        ]

    def __str__(self):
        return self.name


class TaxCode(TenantOwnedModel):
    """A rate of GST, between two days. Rates are the academy's own list and never in the code."""

    class Kind(models.TextChoices):
        TAXABLE = "taxable", "Taxable"
        NIL = "nil", "Nil rated"
        EXEMPT = "exempt", "Exempt"
        OUTSIDE = "outside", "Outside GST"

    name = models.CharField(max_length=60)
    kind = models.CharField(max_length=8, choices=Kind.choices, default=Kind.TAXABLE)
    rate = models.DecimalField(
        max_digits=5, decimal_places=2, default=0, validators=[MinValueValidator(0)]
    )
    first = models.DateField(null=True, blank=True)
    last = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["rate", "name", "id"]
        constraints = [
            models.UniqueConstraint(fields=["academy", "name"], name="tax_code_name_once")
        ]

    def __str__(self):
        return self.name


def tax_amounts() -> tuple:
    return positive(default=0), positive(default=0), positive(default=0), positive(default=0)


class Bill(TenantOwnedModel):
    """A bill from a vendor, or an invoice to a customer. `ledger.trade` is all that changes it."""

    class Kind(models.TextChoices):
        BILL = "bill", "Bill"
        INVOICE = "invoice", "Invoice"

    Status = Voucher.Status  # an invoice is never waiting: issuing it posts it

    kind = models.CharField(max_length=7, choices=Kind.choices)
    party = models.ForeignKey(Party, on_delete=models.RESTRICT, related_name="bills")
    number = models.CharField(max_length=60, blank=True)  # the vendor's own, or ours once issued
    day = models.DateField()
    due_on = models.DateField()
    note = models.CharField(max_length=300, blank=True)
    status = models.CharField(
        max_length=9, choices=Voucher.Status.choices, default=Voucher.Status.DRAFT
    )
    # Where it is supplied. Empty: worked out from the two parties.
    place = models.CharField(max_length=2, choices=STATE_NAMES.items(), blank=True)
    inclusive = models.BooleanField(default=False)  # the prices of its lines contain GST
    reverse_charge = models.BooleanField(default=False)  # we pay its GST to the government
    taxable, cgst, sgst, igst = tax_amounts()
    round_off = models.DecimalField(max_digits=4, decimal_places=2, default=0)
    total = positive(default=0)  # what is paid for it
    printed = models.JSONField(default=dict, blank=True)  # both parties as they were when posted
    paid = positive(default=0)
    decision_note = models.CharField(max_length=300, blank=True)
    entry = models.OneToOneField(
        JournalEntry, null=True, blank=True, on_delete=models.RESTRICT, related_name="bill"
    )
    once = models.UUIDField(null=True, blank=True)
    by_user = user_link()

    class Meta:
        ordering = ["-day", "-id"]
        indexes = [
            models.Index(fields=["academy", "kind", "status", "-day"]),
            models.Index(fields=["party", "-day"]),
        ]
        constraints = [
            models.UniqueConstraint(fields=["academy", "once"], name="bill_sent_once"),
            # The same bill is not entered twice. A cancelled one does not count.
            models.UniqueConstraint(
                fields=["party", "number"], condition=~Q(number="") & ~Q(status="cancelled"),
                name="bill_number_once",
            ),
            models.CheckConstraint(
                condition=Q(paid__lte=models.F("total")), name="bill_not_overpaid"
            ),
        ]  # fmt: skip

    def __str__(self):
        return f"{self.get_kind_display()} {self.number}".strip()

    @property
    def left(self):
        return self.total - self.paid


class BillLine(TenantOwnedModel):
    bill = models.ForeignKey(Bill, on_delete=models.CASCADE, related_name="lines")
    ledger = models.ForeignKey(Ledger, on_delete=models.RESTRICT, related_name="+")
    detail = models.CharField(max_length=160)
    quantity = positive(default=1)
    rate = positive()
    amount = positive()  # quantity times rate, as it was typed
    tax = models.ForeignKey(
        TaxCode, null=True, blank=True, on_delete=models.RESTRICT, related_name="+"
    )
    hsn = models.CharField(max_length=8, blank=True)
    claim = models.BooleanField(default=True)  # of a bill: its GST can be claimed back
    taxable, cgst, sgst, igst = tax_amounts()

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return self.detail


class BillFile(StoredFile):
    FOLDER = "bills"

    bill = models.ForeignKey(Bill, on_delete=models.CASCADE, related_name="files")


class Receipt(TenantOwnedModel):
    """Money a customer paid for an invoice, in full or in part."""

    invoice = models.ForeignKey(Bill, on_delete=models.RESTRICT, related_name="receipts")
    amount = positive()
    received_on = models.DateField()
    ledger = models.ForeignKey(Ledger, on_delete=models.RESTRICT, related_name="+")
    reference = models.CharField(max_length=120, blank=True)
    entry = models.OneToOneField(
        JournalEntry, null=True, blank=True, on_delete=models.RESTRICT, related_name="receipt"
    )
    undone_note = models.CharField(max_length=300, blank=True)  # why it was undone, if it was
    once = models.UUIDField(null=True, blank=True)
    by_user = user_link()

    class Meta:
        ordering = ["-received_on", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["academy", "once"], name="receipt_sent_once")
        ]

    def __str__(self):
        return str(self.entry or self.amount)


# --- GST ---------------------------
class TaxLine(TenantOwnedModel):
    """One rate of GST on one posted document, as the returns count it. Written by `ledger.gst`."""

    class Side(models.TextChoices):
        SALE = "sale", "Sale"
        PURCHASE = "purchase", "Purchase"

    side = models.CharField(max_length=8, choices=Side.choices)
    bill = models.ForeignKey(
        Bill, null=True, blank=True, on_delete=models.RESTRICT, related_name="tax_lines"
    )
    # A student's payment, for which there is no invoice here.
    fee = models.ForeignKey(
        "enrollments.Payment", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    entry = models.ForeignKey(JournalEntry, on_delete=models.RESTRICT, related_name="+")
    # The first day of the month it counts in. Empty: its credit is held back for now.
    month = models.DateField(null=True, blank=True)
    day = models.DateField()
    number = models.CharField(max_length=60)
    name = models.CharField(max_length=150)
    gstin = models.CharField(max_length=15, blank=True)
    place = models.CharField(max_length=2, choices=STATE_NAMES.items())
    is_inter = models.BooleanField(default=False)
    is_import = models.BooleanField(default=False)
    is_reverse = models.BooleanField(default=False)
    is_claimed = models.BooleanField(default=False)
    kind = models.CharField(max_length=8, choices=TaxCode.Kind.choices)
    rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    hsn = models.CharField(max_length=8, blank=True)
    quantity = positive(default=1)
    taxable, cgst, sgst, igst = tax_amounts()
    document_total = positive()
    is_undone = models.BooleanField(default=False)

    class Meta:
        ordering = ["-day", "-id"]
        indexes = [models.Index(fields=["academy", "side", "month"])]

    def __str__(self):
        return f"{self.number}: {self.rate}%"


class GstReturn(TenantOwnedModel):
    """A month or a quarter whose GST is settled. What it counted cannot change after that."""

    first = models.DateField()
    last = models.DateField()
    figures = models.JSONField()
    to_pay = positive()
    entry = models.OneToOneField(
        JournalEntry, null=True, blank=True, on_delete=models.RESTRICT, related_name="+"
    )
    filed_on = models.DateField(null=True, blank=True)
    reference = models.CharField(max_length=30, blank=True)  # the ARN that the portal gives
    by_user = user_link()

    class Meta:
        ordering = ["-first"]
        constraints = [
            models.UniqueConstraint(fields=["academy", "first"], name="one_gst_return_per_period")
        ]

    def __str__(self):
        return f"GST of {self.first:%B %Y}" + (
            f" to {self.last:%B %Y}" if self.first.month != self.last.month else ""
        )


# --- bank statements ---------------------------
class BankStatement(TenantOwnedModel):
    """One file from the bank. Only its rows are kept."""

    ledger = models.ForeignKey(Ledger, on_delete=models.RESTRICT, related_name="+")
    file_name = models.CharField(max_length=200)
    first = models.DateField()
    last = models.DateField()
    added = models.PositiveIntegerField()
    known = models.PositiveIntegerField(default=0)  # rows that were here already
    head = models.JSONField(default=list)  # its column names, to read the next one the same way
    columns = models.JSONField(default=dict)
    by_user = user_link()

    class Meta:
        ordering = ["-last", "-id"]

    def __str__(self):
        return self.file_name


class BankMatch(TenantOwnedModel):
    """Rows of the bank and lines of the books that are the same money. Both make one sum."""

    class How(models.TextChoices):
        REFERENCE = "reference", "By its reference"
        AMOUNT = "amount", "By amount and date"
        HAND = "hand", "By hand"
        MADE = "made", "Added from the statement"
        UNDONE = "undone", "Undone in the books"

    ledger = models.ForeignKey(Ledger, on_delete=models.RESTRICT, related_name="+")
    how = models.CharField(max_length=9, choices=How.choices)
    by_user = user_link()

    def __str__(self):
        return self.get_how_display()


class BookMatch(TenantOwnedModel):
    """A posted line that was found in the bank. It is beside the line, which never changes."""

    match = models.ForeignKey(BankMatch, on_delete=models.CASCADE, related_name="books")
    line = models.OneToOneField(JournalLine, on_delete=models.RESTRICT, related_name="found")

    def __str__(self):
        return str(self.line_id)


class BankLine(TenantOwnedModel):
    statement = models.ForeignKey(BankStatement, on_delete=models.CASCADE, related_name="lines")
    ledger = models.ForeignKey(Ledger, on_delete=models.RESTRICT, related_name="+")
    day = models.DateField()
    text = models.CharField(max_length=300, blank=True)
    reference = models.CharField(max_length=60, blank=True)
    amount = models.DecimalField(max_digits=14, decimal_places=2)  # money in is positive
    balance = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    mark = models.CharField(max_length=64)  # the same row in another file has the same mark
    match = models.ForeignKey(
        BankMatch, null=True, blank=True, on_delete=models.SET_NULL, related_name="bank"
    )
    voucher = models.ForeignKey(  # made from this row
        Voucher, null=True, blank=True, on_delete=models.SET_NULL, related_name="bank_lines"
    )

    class Meta:
        ordering = ["-day", "-id"]
        indexes = [models.Index(fields=["ledger", "-day", "-id"])]
        constraints = [
            models.UniqueConstraint(fields=["ledger", "mark"], name="bank_row_once"),
            models.CheckConstraint(condition=~Q(amount=0), name="bank_row_has_amount"),
        ]

    def __str__(self):
        return f"{self.day} {self.amount}"


class BankCheck(TenantOwnedModel):
    """The books and the bank agreed on this day. What was matched until then is fixed."""

    ledger = models.ForeignKey(Ledger, on_delete=models.RESTRICT, related_name="+")
    until = models.DateField()
    books = models.DecimalField(max_digits=14, decimal_places=2)
    bank = models.DecimalField(max_digits=14, decimal_places=2)
    waiting = models.DecimalField(max_digits=14, decimal_places=2)  # in the books, not in the bank
    by_user = user_link()

    class Meta:
        ordering = ["-until", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["ledger", "until"], name="one_bank_check_per_day")
        ]

    def __str__(self):
        return f"{self.ledger} until {self.until}"
