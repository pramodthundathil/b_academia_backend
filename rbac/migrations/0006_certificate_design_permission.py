"""Existing academies can design their certificate, as new academies can from the catalog."""

from django.db import migrations
from django.utils import timezone


def forwards(apps, schema_editor):
    Permission = apps.get_model("rbac", "Permission")
    Role = apps.get_model("rbac", "Role")
    manage, _ = Permission.objects.get_or_create(
        codename="certificate_template.manage", defaults={"module": "result"}
    )
    for role in Role._base_manager.filter(is_system=True, base_type="academy_admin"):
        role.permissions.add(manage)
        # The cached permissions are keyed by this time.
        Role._base_manager.filter(pk=role.pk).update(updated_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [("rbac", "0005_only_academy_issues_certificates")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
