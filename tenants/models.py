from datetime import timedelta
from decimal import Decimal
from zoneinfo import available_timezones

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator, RegexValidator
from django.db import models
from django.utils import timezone

from common.gst import STATE_NAMES, STATES, gstin_format
from common.models import TenantOwnedModel, TimeStampedModel

RESERVED_SLUGS = {
    "www", "admin", "api", "app", "panel", "static", "media", "mail", "smtp", "ftp", "cdn",
    "help", "support", "status", "blog", "docs", "verify", "health", "account", "invite",
}  # fmt: skip

hex_colour = RegexValidator(r"^#[0-9A-Fa-f]{6}$", "Use a colour like #6C47FF.")
slug_format = RegexValidator(
    r"^[a-z0-9](?:[a-z0-9-]{1,48}[a-z0-9])$",
    "Use 3 to 50 lowercase letters, numbers and hyphens. Start and end with a letter or number.",
)


def validate_slug_allowed(value: str) -> None:
    if value in RESERVED_SLUGS:
        raise ValidationError("This web address is reserved. Choose another.")


def validate_timezone(value: str) -> None:
    if value not in available_timezones():
        raise ValidationError("Choose a timezone from the list.")


class Academy(TimeStampedModel):
    class Status(models.TextChoices):
        TRIAL = "trial", "Trial"
        ACTIVE = "active", "Active"
        SUSPENDED = "suspended", "Suspended"
        CANCELLED = "cancelled", "Cancelled"

    class SuspendedBy(models.TextChoices):
        NONE = "", "-"
        BILLING = "billing", "Billing"
        ADMIN = "admin", "Super Admin"

    class Currency(models.TextChoices):
        INR = "INR", "INR - Indian Rupee"
        AED = "AED", "AED - UAE Dirham"
        SAR = "SAR", "SAR - Saudi Riyal"
        USD = "USD", "USD - US Dollar"
        GBP = "GBP", "GBP - Pound Sterling"
        EUR = "EUR", "EUR - Euro"

    name = models.CharField(max_length=150)
    slug = models.CharField(
        "web address", max_length=50, unique=True, validators=[slug_format, validate_slug_allowed]
    )
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.TRIAL)
    suspended_by = models.CharField(
        max_length=10, choices=SuspendedBy.choices, default=SuspendedBy.NONE, blank=True
    )
    cancelled_at = models.DateTimeField(null=True, blank=True)
    country = models.CharField(max_length=60, default="India")
    timezone = models.CharField(
        max_length=64, default="Asia/Kolkata", validators=[validate_timezone]
    )
    currency = models.CharField(max_length=3, choices=Currency.choices, default=Currency.INR)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="owned_academies"
    )
    custom_domain = models.CharField(max_length=200, blank=True)
    payout_account_ref = models.CharField(max_length=100, blank=True)
    razorpay_key_id = models.CharField(max_length=100, blank=True)
    razorpay_key_secret = models.CharField(max_length=200, blank=True)
    razorpay_webhook_secret = models.CharField(max_length=200, blank=True)
    # Printed on the GST invoices we send this academy.
    legal_name = models.CharField(
        max_length=150, blank=True, help_text="If different from the academy name."
    )
    gstin = models.CharField("GSTIN", max_length=15, blank=True, validators=[gstin_format])
    billing_address = models.TextField(max_length=300, blank=True)
    state = models.CharField(
        max_length=2, choices=STATES, blank=True, help_text="Decides CGST + SGST or IGST."
    )

    class Meta:
        verbose_name_plural = "academies"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["status", "-created_at"]),
            models.Index(fields=["-created_at", "-id"]),
            models.Index(fields=["name"]),
        ]

    def __str__(self):
        return self.name

    @property
    def web_address(self) -> str:
        return f"{self.slug}.{settings.PLATFORM_DOMAIN}"

    @property
    def is_indian(self) -> bool:
        return self.country.strip().lower() == "india"

    @property
    def is_razorpay_ready(self) -> bool:
        return bool(self.razorpay_key_id and self.razorpay_key_secret)


class AcademyBranding(TimeStampedModel):
    academy = models.OneToOneField(Academy, on_delete=models.CASCADE, related_name="branding")
    logo = models.CharField(max_length=255, blank=True)
    favicon = models.CharField(max_length=255, blank=True)
    primary_color = models.CharField(max_length=7, default="#6C47FF", validators=[hex_colour])
    secondary_color = models.CharField(max_length=7, default="#17142B", validators=[hex_colour])
    certificate_signature_image = models.CharField(max_length=255, blank=True)
    support_email = models.EmailField(blank=True)
    support_phone = models.CharField(max_length=20, blank=True)

    def __str__(self):
        return f"Branding for {self.academy}"


class PlatformPlan(TimeStampedModel):
    code = models.SlugField(max_length=30, unique=True)
    name = models.CharField(max_length=60)
    max_students = models.PositiveIntegerField()
    max_trainers = models.PositiveIntegerField()
    storage_gb = models.PositiveIntegerField("storage (GB)")
    live_hours_month = models.PositiveIntegerField("live hours per month")
    transaction_fee_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("0"),
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    features = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return self.name


def period_label(months: int) -> str:
    names = {1: "Monthly", 3: "Quarterly", 6: "Half-yearly", 12: "Yearly"}
    return names.get(months) or (
        f"Every {months // 12} years" if months % 12 == 0 else f"Every {months} months"
    )


class PlanPrice(TimeStampedModel):
    """One way to pay for a plan, such as 4,999 every 3 months."""

    plan = models.ForeignKey(PlatformPlan, on_delete=models.CASCADE, related_name="prices")
    months = models.PositiveSmallIntegerField(
        "billed every (months)", validators=[MinValueValidator(1), MaxValueValidator(120)]
    )
    amount = models.DecimalField(
        "price", max_digits=12, decimal_places=2, validators=[MinValueValidator(0)]
    )
    is_active = models.BooleanField("available", default=True)

    class Meta:
        ordering = ["plan_id", "months"]
        constraints = [
            models.UniqueConstraint(fields=["plan", "months"], name="one_price_per_plan_period")
        ]

    def __str__(self):
        return f"{self.plan.name}, {self.label.lower()}: {self.amount:,.2f}"

    @property
    def label(self) -> str:
        return period_label(self.months)


class Discount(TimeStampedModel):
    class Type(models.TextChoices):
        PERCENT = "percent", "Percent"
        FLAT = "flat", "Fixed amount"

    name = models.CharField(
        max_length=60, unique=True, help_text="Printed on the invoice, such as Launch offer."
    )
    type = models.CharField(max_length=10, choices=Type.choices, default=Type.PERCENT)
    value = models.DecimalField(
        max_digits=12, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))]
    )
    invoices = models.PositiveSmallIntegerField(
        "number of invoices",
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
        help_text="How many invoices it applies to. Leave empty for every invoice.",
    )
    valid_until = models.DateField(
        "last day to give it", null=True, blank=True, help_text="Leave empty for no end date."
    )
    is_active = models.BooleanField("available", default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        off = f"{self.value.normalize():f}%" if self.type == "percent" else f"{self.value:,.2f}"
        return f"{self.name} ({off} off)"

    def clean(self):
        super().clean()
        if self.type == self.Type.PERCENT and self.value is not None and self.value > 100:
            raise ValidationError({"value": "A percentage cannot be more than 100."})

    @property
    def can_be_given(self) -> bool:
        return self.is_active and not (self.valid_until and self.valid_until < timezone.localdate())

    def off(self, price: Decimal) -> Decimal:
        value = price * self.value / 100 if self.type == self.Type.PERCENT else self.value
        return min(value.quantize(Decimal("0.01")), price)


class BillingSettings(TimeStampedModel):
    """Our own company and GST details. One row."""

    legal_name = models.CharField("company legal name", max_length=150)
    address = models.TextField("company address", max_length=300)
    state = models.CharField(max_length=2, choices=STATES)
    gstin = models.CharField("GSTIN", max_length=15, validators=[gstin_format])
    sac_code = models.CharField(
        "SAC code",
        max_length=8,
        validators=[RegexValidator(r"^[0-9]{4,8}$", "Use 4 to 8 digits.")],
        help_text="The GST service code for your software subscription. Your accountant knows it.",
    )
    gst_rate = models.DecimalField(
        "GST rate (%)",
        max_digits=5,
        decimal_places=2,
        default=Decimal("18"),
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    prices_include_gst = models.BooleanField(
        "plan prices",
        default=False,
        choices=[
            (False, "Exclude GST: added on top of the price"),
            (True, "Include GST: already inside the price"),
        ],
    )
    invoice_prefix = models.CharField(
        max_length=4,
        default="BA",
        validators=[RegexValidator(r"^[A-Z0-9]{1,4}$", "Use 1 to 4 capital letters or digits.")],
    )
    payment_details = models.TextField(
        max_length=400, blank=True, help_text="Bank or UPI details, printed on unpaid invoices."
    )

    def __str__(self):
        return "Billing settings"

    @classmethod
    def load(cls) -> "BillingSettings":
        """The saved settings, or unsaved defaults when nothing is set up yet."""
        return cls.objects.filter(pk=1).first() or cls(pk=1)

    @property
    def is_ready(self) -> bool:
        return all([self.legal_name, self.address, self.state, self.gstin, self.sac_code])


class InvoiceSequence(models.Model):
    """Gapless invoice numbers for each financial year, as GST requires."""

    financial_year = models.CharField(max_length=5, unique=True)
    last_number = models.PositiveIntegerField(default=0)

    def __str__(self):
        return f"{self.financial_year}: {self.last_number}"


class AcademySubscription(TimeStampedModel):
    class Status(models.TextChoices):
        TRIAL = "trial", "Trial"
        ACTIVE = "active", "Active"
        PAST_DUE = "past_due", "Past due"
        EXPIRED = "expired", "Expired"
        CANCELLED = "cancelled", "Cancelled"

    academy = models.OneToOneField(Academy, on_delete=models.CASCADE, related_name="subscription")
    plan = models.ForeignKey(PlatformPlan, on_delete=models.PROTECT, related_name="subscriptions")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.TRIAL)
    plan_price = models.ForeignKey(
        PlanPrice, on_delete=models.PROTECT, related_name="subscriptions"
    )
    discount = models.ForeignKey(
        Discount, null=True, blank=True, on_delete=models.PROTECT, related_name="subscriptions"
    )
    discount_left = models.PositiveSmallIntegerField(null=True, blank=True)  # None = every invoice
    trial_ends_at = models.DateTimeField(null=True, blank=True)
    current_period_start = models.DateTimeField(null=True, blank=True)
    current_period_end = models.DateTimeField(null=True, blank=True)
    cancel_at_period_end = models.BooleanField(default=False)
    gateway_subscription_ref = models.CharField(max_length=100, blank=True)
    last_reminder_key = models.CharField(max_length=60, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["status", "trial_ends_at"]),
            models.Index(fields=["status", "current_period_end"]),
            models.Index(fields=["-created_at", "-id"]),
        ]

    def __str__(self):
        return f"{self.academy} - {self.plan}"

    @property
    def active_discount(self) -> Discount | None:
        return self.discount if self.discount and self.discount_left != 0 else None

    @property
    def is_paid_ahead(self) -> bool:
        """Paid during the trial: the plan starts by itself when the trial ends."""
        return self.status == self.Status.TRIAL and self.current_period_end is not None

    @property
    def trial_days_left(self) -> int | None:
        if self.status != self.Status.TRIAL or not self.trial_ends_at:
            return None
        left = self.trial_ends_at - timezone.now()
        return max(0, -(-left // timedelta(days=1)))  # round up

    @property
    def ends_at(self):
        return self.current_period_end or self.trial_ends_at


class UsageCounter(TenantOwnedModel):
    period = models.CharField(max_length=7, help_text="YYYY-MM")
    students_active = models.PositiveIntegerField(default=0)
    trainers = models.PositiveIntegerField(default=0)
    storage_bytes = models.PositiveBigIntegerField(default=0)
    live_minutes = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["academy", "period"], name="usage_per_period")
        ]

    def __str__(self):
        return f"{self.academy_id} {self.period}"


class PlatformInvoice(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PAID = "paid", "Paid"
        VOID = "void", "Void"

    academy = models.ForeignKey(Academy, on_delete=models.PROTECT, related_name="invoices")
    plan = models.ForeignKey(PlatformPlan, on_delete=models.PROTECT, related_name="+")
    amount = models.DecimalField("taxable value", max_digits=12, decimal_places=2)
    tax = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    months = models.PositiveSmallIntegerField(default=1)
    list_price = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    discount = models.ForeignKey(
        Discount, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    discount_name = models.CharField(max_length=80, blank=True)
    discount_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0"))
    prices_include_gst = models.BooleanField(default=False)
    cgst = models.DecimalField("CGST", max_digits=12, decimal_places=2, default=Decimal("0"))
    sgst = models.DecimalField("SGST", max_digits=12, decimal_places=2, default=Decimal("0"))
    igst = models.DecimalField("IGST", max_digits=12, decimal_places=2, default=Decimal("0"))
    # Copies taken when issued, so later edits never rewrite an old invoice.
    seller = models.JSONField(default=dict)
    buyer = models.JSONField(default=dict)
    number = models.CharField(max_length=16, null=True, unique=True)  # noqa: DJ001
    currency = models.CharField(max_length=3)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    issued_at = models.DateTimeField(default=timezone.now)
    due_at = models.DateTimeField()
    paid_at = models.DateTimeField(null=True, blank=True)
    payment_reference = models.CharField(max_length=120, blank=True)
    gateway_order_id = models.CharField(max_length=40, null=True, unique=True)  # noqa: DJ001
    period_start = models.DateTimeField(null=True, blank=True)
    period_end = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-issued_at", "-id"]
        constraints = [
            # One open invoice per academy: the renewal job can never bill twice.
            models.UniqueConstraint(
                fields=["academy"],
                condition=models.Q(status="pending"),
                name="one_pending_invoice_per_academy",
            )
        ]
        indexes = [
            models.Index(fields=["status", "-issued_at"]),
            models.Index(fields=["-issued_at", "-id"]),
        ]

    def __str__(self):
        return self.number

    @property
    def total(self) -> Decimal:
        return self.amount + self.tax

    @property
    def period_label(self) -> str:
        return period_label(self.months)

    @property
    def place_of_supply(self) -> str:
        return STATE_NAMES.get(self.buyer.get("state", ""), "")
