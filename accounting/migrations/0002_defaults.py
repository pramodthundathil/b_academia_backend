from django.db import migrations

CATEGORIES = [
    # name, kind, counts in profit, code
    ("Subscription fees", "income", True, "subscription"),
    ("Other income", "income", True, None),
    ("Owner money in", "income", False, None),
    ("Salaries", "expense", True, None),
    ("Rent", "expense", True, None),
    ("Software and hosting", "expense", True, None),
    ("Marketing", "expense", True, None),
    ("Bank charges", "expense", True, None),
    ("Other expense", "expense", True, None),
    ("GST paid to government", "expense", False, None),
    ("Owner money out", "expense", False, None),
]


def seed(apps, schema_editor):
    for name in ("Bank", "Cash"):
        apps.get_model("accounting", "Account").objects.get_or_create(name=name)
    for name, kind, counts, code in CATEGORIES:
        apps.get_model("accounting", "Category").objects.get_or_create(
            name=name, kind=kind, defaults={"counts_in_profit": counts, "code": code}
        )


class Migration(migrations.Migration):
    dependencies = [("accounting", "0001_initial")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
