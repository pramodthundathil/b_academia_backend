"""Only the academy issues certificates: trainers lose what 0004 gave them."""

from django.db import migrations
from django.utils import timezone


def forwards(apps, schema_editor):
    Permission = apps.get_model("rbac", "Permission")
    Role = apps.get_model("rbac", "Role")
    issue = Permission.objects.filter(codename="certificate.issue").first()
    if issue is None:
        return
    for role in Role._base_manager.filter(base_type="trainer", permissions=issue):
        role.permissions.remove(issue)
        # The cached permissions are keyed by this time.
        Role._base_manager.filter(pk=role.pk).update(updated_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [("rbac", "0004_certificate_permissions")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
