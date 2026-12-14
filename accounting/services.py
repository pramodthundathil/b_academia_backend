from django.db import transaction

from accounting.models import Account, Category, Entry, Kind
from common import audit
from common.exceptions import BusinessError

ENTRY_FIELDS = ["date", "category", "account", "party", "amount", "tax", "reference", "note"]


@transaction.atomic
def save_entry(entry: Entry, *, actor) -> Entry:
    if entry.invoice_id or entry.is_void:
        raise BusinessError("Invoice payments and void entries cannot be edited.")
    if entry.pk is None:
        entry.created_by = actor
    return audit.save_and_record(entry, "entry", ENTRY_FIELDS, actor=actor)


@transaction.atomic
def void_entry(entry: Entry, *, actor, reason: str) -> None:
    entry = Entry.objects.select_for_update().get(pk=entry.pk)
    if entry.invoice_id:
        raise BusinessError("This entry belongs to a paid invoice.")
    if entry.is_void:
        raise BusinessError("This entry is already void.")
    entry.is_void = True
    entry.save()
    audit.record("entry.voided", entry, actor=actor, reason=reason)


@transaction.atomic
def save_account(account: Account, *, actor) -> Account:
    fields = ["name", "opening_balance", "is_active"]
    return audit.save_and_record(account, "account", fields, actor=actor)


@transaction.atomic
def save_category(category: Category, *, actor) -> Category:
    if category.pk:
        stored = Category.objects.get(pk=category.pk)
        if stored.kind != category.kind and stored.entries.exists():
            raise BusinessError("This category already has entries, so its type cannot change.")
        if stored.code and (stored.kind != category.kind or not category.is_active):
            raise BusinessError("Invoice payments use this category. You can only rename it.")
    fields = ["name", "kind", "counts_in_profit", "is_active"]
    return audit.save_and_record(category, "category", fields, actor=actor)


def record_invoice_payment(invoice, *, account: Account, date, actor) -> Entry | None:
    """Called inside the transaction that marks an invoice as paid."""
    if not invoice.total:
        return None  # fully discounted: no money moved
    category, _ = Category.objects.get_or_create(
        code=Category.SUBSCRIPTION, defaults={"name": "Subscription fees", "kind": Kind.INCOME}
    )
    return Entry.objects.create(
        date=date,
        category=category,
        account=account,
        party=invoice.academy.name,
        amount=invoice.total,
        tax=invoice.tax,
        reference=invoice.payment_reference,
        note=f"Invoice {invoice.number}",
        invoice=invoice,
        created_by=actor,
    )
