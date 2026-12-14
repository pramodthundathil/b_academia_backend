from django.db import migrations

MONTHS = {"monthly": 1, "yearly": 12}


def forwards(apps, schema_editor):
    get = lambda name: apps.get_model("tenants", name)  # noqa: E731
    prices = {}
    for plan in get("PlatformPlan").objects.all():
        for months, amount in ((1, plan.price_monthly), (12, plan.price_yearly)):
            prices[plan.pk, months], _ = get("PlanPrice").objects.get_or_create(
                plan=plan, months=months, defaults={"amount": amount}
            )
    for sub in get("AcademySubscription").objects.all():
        sub.plan_price = prices[sub.plan_id, MONTHS[sub.billing_cycle]]
        sub.save(update_fields=["plan_price"])
    for invoice in get("PlatformInvoice").objects.all():
        invoice.months = MONTHS[invoice.billing_cycle]
        invoice.list_price = invoice.amount
        invoice.number = f"BA-{invoice.pk:06d}"
        invoice.save(update_fields=["months", "list_price", "number"])


def backwards(apps, schema_editor):
    get = lambda name: apps.get_model("tenants", name)  # noqa: E731
    for price in get("PlanPrice").objects.filter(months__in=(1, 12)):
        field = "price_monthly" if price.months == 1 else "price_yearly"
        get("PlatformPlan").objects.filter(pk=price.plan_id).update(**{field: price.amount})
    for model, months in (("AcademySubscription", "plan_price__months"),
                          ("PlatformInvoice", "months")):
        get(model).objects.filter(**{months: 12}).update(billing_cycle="yearly")


class Migration(migrations.Migration):
    dependencies = [("tenants", "0004_prepare_billing_change")]
    operations = [migrations.RunPython(forwards, backwards)]
