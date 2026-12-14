from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tenants", "0003_billing_gst_add")]
    operations = [
        migrations.RenameField("platforminvoice", "invoice_no", "number"),
        # Nullable first, so the later removal of these columns can be reversed.
        migrations.AlterField(
            "platformplan",
            "price_monthly",
            models.DecimalField(max_digits=12, decimal_places=2, null=True),
        ),
        migrations.AlterField(
            "platformplan",
            "price_yearly",
            models.DecimalField(max_digits=12, decimal_places=2, null=True),
        ),
        migrations.AlterField(
            "platforminvoice", "billing_cycle", models.CharField(max_length=10, default="monthly")
        ),
    ]
