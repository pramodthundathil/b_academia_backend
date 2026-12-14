from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models

from common.models import TimeStampedModel


class Kind(models.TextChoices):
    INCOME = "income", "Income"
    EXPENSE = "expense", "Expense"


class Account(TimeStampedModel):
    """Where the money sits: a bank account, cash, a wallet."""

    name = models.CharField(max_length=60, unique=True)
    opening_balance = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0"))
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Category(TimeStampedModel):
    SUBSCRIPTION = "subscription"

    name = models.CharField(max_length=60)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    counts_in_profit = models.BooleanField(
        default=True,
        help_text="Turn off for money that is not income or cost, such as GST paid to the "
        "government or money the owner puts in.",
    )
    code = models.CharField(max_length=20, unique=True, null=True, editable=False)  # noqa: DJ001
    is_active = models.BooleanField(default=True)

    class Meta:
        verbose_name_plural = "categories"
        ordering = ["kind", "name"]
        constraints = [models.UniqueConstraint(fields=["name", "kind"], name="category_name_kind")]

    def __str__(self):
        return f"{self.get_kind_display()}: {self.name}"


class Entry(TimeStampedModel):
    """One movement of money. Invoice payments create entries automatically."""

    date = models.DateField()
    kind = models.CharField(max_length=10, choices=Kind.choices, editable=False)
    category = models.ForeignKey(Category, on_delete=models.PROTECT, related_name="entries")
    account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="entries")
    party = models.CharField("paid to or received from", max_length=150)
    amount = models.DecimalField(
        "total amount",
        max_digits=14,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    tax = models.DecimalField(
        "GST inside this amount",
        max_digits=14,
        decimal_places=2,
        default=Decimal("0"),
        validators=[MinValueValidator(0)],
    )
    reference = models.CharField(max_length=120, blank=True)
    note = models.CharField(max_length=300, blank=True)
    invoice = models.OneToOneField(
        "tenants.PlatformInvoice",
        null=True,
        blank=True,
        editable=False,
        on_delete=models.PROTECT,
        related_name="entry",
    )
    is_void = models.BooleanField(default=False, editable=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, editable=False, on_delete=models.SET_NULL,
        related_name="+",
    )  # fmt: skip

    class Meta:
        verbose_name_plural = "entries"
        ordering = ["-date", "-id"]
        indexes = [
            models.Index(fields=["-date", "-id"]),
            models.Index(fields=["kind", "date"]),
        ]

    def __str__(self):
        return f"{self.party} {self.amount}"

    def clean(self):
        super().clean()
        if self.amount is not None and self.tax is not None and self.tax >= self.amount:
            raise ValidationError({"tax": "GST must be less than the total amount."})

    def save(self, *args, **kwargs):
        self.kind = self.category.kind
        super().save(*args, **kwargs)
