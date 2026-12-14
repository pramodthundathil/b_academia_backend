from django.db import migrations

# PLACEHOLDER prices and limits: the docs name these four plans but give no numbers.
# Edit them in the panel under Plans before inviting a real academy.
PLANS = [
    # code, name, monthly, yearly, students, trainers, storage GB, live hours, fee %
    ("starter", "Starter", 999, 9990, 50, 3, 10, 20, 5),
    ("basic", "Basic", 1999, 19990, 150, 8, 50, 60, 4),
    ("growth", "Growth", 4999, 49990, 500, 25, 200, 200, 3),
    ("pro", "Pro", 9999, 99990, 2000, 100, 1000, 800, 2),
]


def seed(apps, schema_editor):
    Plan = apps.get_model("tenants", "PlatformPlan")
    for code, name, monthly, yearly, students, trainers, storage, hours, fee in PLANS:
        Plan.objects.get_or_create(
            code=code,
            defaults={
                "name": name,
                "price_monthly": monthly,
                "price_yearly": yearly,
                "max_students": students,
                "max_trainers": trainers,
                "storage_gb": storage,
                "live_hours_month": hours,
                "transaction_fee_percent": fee,
            },
        )


class Migration(migrations.Migration):
    dependencies = [("tenants", "0001_initial")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
