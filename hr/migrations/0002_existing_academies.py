"""Existing academies get what new ones get from `hr.setup`, and an HR record for everyone who
works there. Their joining date is when they first signed in: HR can correct it."""

from zoneinfo import ZoneInfo

from django.db import migrations

COMPONENTS = [
    ("Basic", "earning", True, ""),
    ("Dearness allowance (DA)", "earning", True, ""),
    ("House rent allowance (HRA)", "earning", False, ""),
    ("Special allowance", "earning", False, ""),
    ("Professional tax", "deduction", False, "pt"),
    ("Income tax (TDS)", "deduction", False, "tds"),
]
LEAVE = [("Casual leave", True, 12), ("Sick leave", True, 12), ("Unpaid leave", False, 0)]
EXPENSES = ["Travel", "Food", "Stationery", "Phone and internet", "Other"]


def forwards(apps, schema_editor):
    get = lambda name: apps.get_model("hr", name)._base_manager  # noqa: E731
    Model = lambda name: apps.get_model("hr", name)  # noqa: E731
    done = set(get("HrSettings").values_list("academy_id", flat=True))
    members = apps.get_model("rbac", "Membership")._base_manager.select_related("user")
    for academy in apps.get_model("tenants", "Academy")._base_manager.exclude(pk__in=done):
        zone = ZoneInfo(academy.timezone)
        people = [
            Model("Employee")(
                academy=academy, membership=m, full_name=m.user.full_name, code=f"EMP{n:03}",
                joined_on=(m.joined_at or m.created_at).astimezone(zone).date(),
            )
            for n, m in enumerate(
                members.filter(academy=academy).exclude(role__base_type="student").order_by("id"),
                start=1,
            )
        ]  # fmt: skip
        get("Employee").bulk_create(people)
        get("HrSettings").create(academy=academy, next_code=len(people) + 1)
        get("PayComponent").bulk_create(
            Model("PayComponent")(
                academy=academy, name=n, kind=k, is_wage=w, goes_to=g, order=i
            )
            for i, (n, k, w, g) in enumerate(COMPONENTS, start=1)
        )
        get("LeaveType").bulk_create(
            Model("LeaveType")(academy=academy, name=n, is_paid=p, days_a_year=d)
            for n, p, d in LEAVE
        )
        get("ExpenseCategory").bulk_create(
            Model("ExpenseCategory")(academy=academy, name=n) for n in EXPENSES
        )


class Migration(migrations.Migration):
    dependencies = [
        ("hr", "0001_initial"),
        ("rbac", "0008_hr_permissions"),
    ]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
