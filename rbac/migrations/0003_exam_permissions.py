"""Existing academies get the new exam permissions, as new academies do from the catalog."""

from django.db import migrations
from django.utils import timezone

NEW = ["exam.view", "exam.grade", "exam_request.decide"]


def forwards(apps, schema_editor):
    Permission = apps.get_model("rbac", "Permission")
    Role = apps.get_model("rbac", "Role")
    have = [
        Permission.objects.get_or_create(codename=code, defaults={"module": "exam"})[0]
        for code in NEW
    ]
    for role in Role._base_manager.filter(
        is_system=True, base_type__in=["academy_admin", "trainer"]
    ):
        role.permissions.add(*have)
        # The cached permissions are keyed by this time.
        Role._base_manager.filter(pk=role.pk).update(updated_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [("rbac", "0002_teaching_permissions")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
