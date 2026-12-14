from datetime import date
from decimal import Decimal

from django.db.models import Case, DecimalField, F, Q, Sum, Value, When
from django.db.models.functions import Coalesce

from accounting.models import Account, Entry, Kind
from common.dates import day_bounds
from tenants.models import PlatformInvoice

ZERO = Value(Decimal("0"), output_field=DecimalField(max_digits=14, decimal_places=2))


def total(expr, **kwargs):
    return Coalesce(Sum(expr, **kwargs), ZERO)


def gst_invoices():
    """Every invoice that counts for GST, whether or not it is paid yet."""
    return PlatformInvoice.objects.exclude(status=PlatformInvoice.Status.VOID)


def gst_totals(invoices) -> dict:
    return invoices.order_by().aggregate(
        taxable=total("amount"),
        cgst=total("cgst"),
        sgst=total("sgst"),
        igst=total("igst"),
        total=total(F("amount") + F("tax")),
        tax=total("tax"),  # last: later expressions would read this name instead of the column
    )


def accounts_with_balance():
    live = Q(entries__is_void=False)
    return Account.objects.annotate(
        balance=F("opening_balance")
        + total("entries__amount", filter=live & Q(entries__kind=Kind.INCOME))
        - total("entries__amount", filter=live & Q(entries__kind=Kind.EXPENSE))
    )


def overview(start: date, end: date) -> dict:
    """Profit is cash-based and excludes GST, which is never the company's own money."""
    entries = Entry.objects.filter(is_void=False, date__range=(start, end))
    profit = entries.filter(category__counts_in_profit=True)
    net = F("amount") - F("tax")
    sums = profit.order_by().aggregate(
        income=total(net, filter=Q(kind=Kind.INCOME)),
        expense=total(net, filter=Q(kind=Kind.EXPENSE)),
    )
    issued_from, issued_to = day_bounds(start, end)
    output = gst_totals(gst_invoices().filter(issued_at__gte=issued_from, issued_at__lt=issued_to))
    other_output = entries.filter(kind=Kind.INCOME, invoice=None).aggregate(v=total("tax"))["v"]
    input_tax = entries.filter(kind=Kind.EXPENSE).aggregate(v=total("tax"))["v"]
    return {
        **sums,
        "profit": sums["income"] - sums["expense"],
        "gst_collected": output["tax"] + other_output,
        "gst_paid": input_tax,
        "gst_due": output["tax"] + other_output - input_tax,
        "categories": list(
            profit.order_by()
            .values("category__name", "kind")
            .annotate(value=total(net))
            .order_by(Case(When(kind=Kind.INCOME, then=0), default=1), "-value")[:30]
        ),
        "accounts": accounts_with_balance().filter(is_active=True)[:10],
    }
