"""Ledgers for GST and rounding, the first list of rates, and the taxable value of older bills."""

from django.db import migrations
from django.db.models import F

WANTED = [  # key, code, name, kind, group
    ("in_cgst", "1203", "CGST to claim", "asset", "Other current assets"),
    ("in_sgst", "1204", "SGST to claim", "asset", "Other current assets"),
    ("in_igst", "1205", "IGST to claim", "asset", "Other current assets"),
    ("gst_payable", "2107", "GST to pay", "liability", "PF, ESI and taxes to pay"),
    ("out_cgst", "2108", "CGST collected", "liability", "PF, ESI and taxes to pay"),
    ("out_sgst", "2109", "SGST collected", "liability", "PF, ESI and taxes to pay"),
    ("out_igst", "2110", "IGST collected", "liability", "PF, ESI and taxes to pay"),
    ("gst_reverse", "2111", "GST on reverse charge", "liability", "PF, ESI and taxes to pay"),
    ("rounding", "5115", "Rounding", "expense", "Running costs"),
]
RATES = [
    ("GST 5%", "taxable", 5),
    ("GST 18%", "taxable", 18),
    ("GST 40%", "taxable", 40),
    ("Nil rated", "nil", 0),
    ("Exempt", "exempt", 0),
    ("Outside GST", "outside", 0),
]


def free(rows, field, value, other):
    """The value, or the next one that nobody uses."""
    while rows.filter(**{field: value}).exists():
        value = other(value)
    return value


def forwards(apps, schema_editor):
    books, group, ledger, code_, bill, line = (
        apps.get_model("ledger", n)._base_manager
        for n in ("Books", "Group", "Ledger", "TaxCode", "Bill", "BillLine")
    )
    for academy_id in books.values_list("academy_id", flat=True):
        own = ledger.filter(academy_id=academy_id)
        groups = group.filter(academy_id=academy_id)
        for key, code, name, kind, heading in WANTED:
            if own.filter(key=key).exists():
                continue
            # "GST to pay" came with the chart already.
            found = own.filter(name=name, key="", money="", group__kind=kind).first()
            if found:
                found.key, found.is_active = key, True
                found.save(update_fields=["key", "is_active"])
                continue
            place = (
                groups.filter(name=heading, kind=kind).first() or groups.filter(kind=kind).first()
            )
            if place is None:
                place = group.create(academy_id=academy_id, name=f"{name} group", kind=kind)
            ledger.create(
                academy_id=academy_id, key=key, group=place,
                code=free(own, "code", code, lambda c: str(int(c) + 1)),
                name=free(own, "name", name, lambda n: f"{n} (GST)"),
            )  # fmt: skip
        for name, kind, rate in RATES:
            code_.get_or_create(
                academy_id=academy_id, name=name, defaults={"kind": kind, "rate": rate}
            )
    bill.update(taxable=F("total"))
    line.update(taxable=F("amount"))


class Migration(migrations.Migration):
    dependencies = [("ledger", "0008_gst_and_bank"), ("rbac", "0012_gst_and_bank_permissions")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
