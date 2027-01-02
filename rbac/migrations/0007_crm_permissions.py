"""Existing academies get the CRM permissions, as new academies do from the catalog."""

from django.db import migrations
from django.utils import timezone

WORK = ["lead.view", "lead.view_all", "lead.create", "lead.update", "lead.assign"]
ALL = [*WORK, "lead.delete", "crm.manage"]


def forwards(apps, schema_editor):
    Permission = apps.get_model("rbac", "Permission")
    Role = apps.get_model("rbac", "Role")
    have = {
        code: Permission.objects.get_or_create(codename=code, defaults={"module": "crm"})[0]
        for code in ALL
    }
    give = {"academy_admin": ALL, "staff": WORK}
    for role in Role._base_manager.filter(is_system=True, base_type__in=give):
        role.permissions.add(*[have[c] for c in give[role.base_type]])
        # The cached permissions are keyed by this time.
        Role._base_manager.filter(pk=role.pk).update(updated_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [("rbac", "0006_certificate_design_permission")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
