"""The ledgers that bills, invoices and student fees are posted to get a fixed meaning."""

from django.db import migrations

WANTED = [  # key, code, name, kind, group
    ("vendors", "2001", "Vendors to pay", "liability", "Money to pay"),
    ("customers", "1102", "Customers to pay us", "asset", "Money to receive"),
    ("tuition", "4001", "Tuition fees", "income", "Fee income"),
]
OLD_NAME = {"Other money to receive": "Customers to pay us"}


def forwards(apps, schema_editor):
    books, group, ledger = (
        apps.get_model("ledger", n)._base_manager for n in ("Books", "Group", "Ledger")
    )
    for academy_id in books.values_list("academy_id", flat=True):
        own = ledger.filter(academy_id=academy_id)
        for key, code, name, kind, heading in WANTED:
            if own.filter(key=key).exists():
                continue
            # The one that came with the chart, unless the academy moved or removed it.
            found = own.filter(code=code, key="", money="", group__kind=kind).first()
            if found:
                new = OLD_NAME.get(found.name, found.name)
                if new != found.name and not own.filter(name=new).exists():
                    found.name = new
                found.key, found.is_active = key, True
                found.save(update_fields=["key", "name", "is_active"])
                continue
            groups = group.filter(academy_id=academy_id)
            place = groups.filter(name=heading, kind=kind).first() or groups.filter(
                kind=kind
            ).first()
            if place is None:
                place = group.create(academy_id=academy_id, name=f"{name} group", kind=kind)
            while own.filter(code=code).exists():
                code = str(int(code) + 1)
            if own.filter(name=name).exists():
                name = f"{name} (bills)"
            ledger.create(academy_id=academy_id, key=key, code=code, name=name, group=place)


class Migration(migrations.Migration):
    dependencies = [("ledger", "0006_bills")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
