"""Existing academies get the new teaching permissions, as new academies do from the catalog."""

from django.db import migrations
from django.utils import timezone

BUILD = [f"{what}.{do}" for what in ("subject", "lesson", "topic")
         for do in ("create", "update", "delete")]
SEE = ["progress.view_students"]
TEACH = [*BUILD, *SEE, "progress.override"]


def forwards(apps, schema_editor):
    Permission = apps.get_model("rbac", "Permission")
    Role = apps.get_model("rbac", "Role")
    have = {}
    for code in TEACH:
        module = "progress" if code.startswith("progress") else "course"
        have[code], _ = Permission.objects.get_or_create(
            codename=code, defaults={"module": module}
        )
    give = {"academy_admin": TEACH, "trainer": TEACH, "staff": SEE}
    for role in Role._base_manager.prefetch_related("permissions"):
        codes = set(give.get(role.base_type, [])) if role.is_system else set()
        if any(p.codename == "course.update" for p in role.permissions.all()):
            codes |= set(BUILD)  # they could already change a curriculum
        if codes:
            role.permissions.add(*[have[c] for c in codes])
            # The cached permissions are keyed by this time.
            Role._base_manager.filter(pk=role.pk).update(updated_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [("rbac", "0001_initial")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
