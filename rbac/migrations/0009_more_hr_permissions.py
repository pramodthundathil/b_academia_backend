"""Academy Admins of existing academies get the newer HR permissions too."""

from django.db import migrations
from django.utils import timezone

ALL = (
    "approval.override hr_request.view loan.view loan.manage letter.manage recruitment.manage "
    "performance.manage training.manage asset.manage hr_notice.manage feedback.view"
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
    dependencies = [("rbac", "0008_hr_permissions")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
