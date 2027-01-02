"""Academy Admins of existing academies get the HR permissions, as new ones do from the catalog."""

from django.db import migrations
from django.utils import timezone

ALL = (
    "employee.view_private employee.manage_private salary.view salary.manage payroll.view "
    "payroll.run payroll.pay staff_leave.view staff_leave.decide staff_attendance.manage "
    "expense.view expense.decide expense.pay hr.manage"
).split()


def forwards(apps, schema_editor):
    Permission = apps.get_model("rbac", "Permission")
    Role = apps.get_model("rbac", "Role")
    have = [
        Permission.objects.get_or_create(codename=code, defaults={"module": "hr"})[0]
        for code in ALL
    ]
    for role in Role._base_manager.filter(is_system=True, base_type="academy_admin"):
        role.permissions.add(*have)
        # The cached permissions are keyed by this time.
        Role._base_manager.filter(pk=role.pk).update(updated_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [("rbac", "0007_crm_permissions")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
