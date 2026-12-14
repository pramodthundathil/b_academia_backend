"""What an academy owes, and the GST details printed on its invoices."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from common.dates import financial_year_label
from common.gst import OUTSIDE_INDIA, STATE_NAMES, Gst, calculate
from tenants.models import Academy, AcademySubscription, BillingSettings, InvoiceSequence


@dataclass(frozen=True)
class Bill:
    list_price: Decimal
    discount: Decimal
    gst: Gst


def place_of_supply(academy: Academy, config: BillingSettings) -> str:
    if not academy.is_indian:
        return OUTSIDE_INDIA
    return academy.state or config.state


def quote(academy: Academy, sub: AcademySubscription, config: BillingSettings) -> Bill:
    """The next invoice: plan price, less discount, with GST."""
    price = sub.plan_price.amount
    discount = sub.active_discount.off(price) if sub.active_discount else Decimal("0.00")
    gst = calculate(
        price - discount,
        config.gst_rate,
        inclusive=config.prices_include_gst,
        same_state=place_of_supply(academy, config) == config.state,
    )
    return Bill(price, discount, gst)


def next_invoice_number(prefix: str, day: date) -> str:
    """Such as BA/26-27/00001. Call inside a transaction: a rollback gives the number back."""
    year = financial_year_label(day)
    InvoiceSequence.objects.get_or_create(financial_year=year)
    sequence = InvoiceSequence.objects.select_for_update().get(financial_year=year)
    sequence.last_number += 1
    sequence.save()
    return f"{prefix}/{year}/{sequence.last_number:05d}"


def seller_details(config: BillingSettings) -> dict:
    return {
        "name": config.legal_name,
        "address": config.address,
        "state": config.state,
        "state_name": STATE_NAMES[config.state],
        "gstin": config.gstin,
        "sac_code": config.sac_code,
        "payment_details": config.payment_details,
    }


def buyer_details(academy: Academy, config: BillingSettings) -> dict:
    return {
        "name": academy.legal_name or academy.name,
        "contact": academy.owner.full_name,
        "email": academy.owner.email,
        "address": academy.billing_address,
        "gstin": academy.gstin,
        "state": place_of_supply(academy, config),
    }
