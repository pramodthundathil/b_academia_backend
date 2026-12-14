"""Existing academies get score cards and certificates, as new academies do from the catalog."""

from django.db import migrations
from django.utils import timezone

TRAINER = ["scorecard.view", "certificate.view", "certificate.issue"]
NEW = {"trainer": TRAINER, "academy_admin": [*TRAINER, "certificate.revoke"]}


def forwards(apps, schema_editor):
    Permission = apps.get_model("rbac", "Permission")
    Role = apps.get_model("rbac", "Role")
    for base_type, codes in NEW.items():
        have = [
            Permission.objects.get_or_create(codename=code, defaults={"module": "result"})[0]
            for code in codes
        ]
        for role in Role._base_manager.filter(is_system=True, base_type=base_type):
            role.permissions.add(*have)
            # The cached permissions are keyed by this time.
            Role._base_manager.filter(pk=role.pk).update(updated_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [("rbac", "0003_exam_permissions")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
