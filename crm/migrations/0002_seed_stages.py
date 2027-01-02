"""Existing academies get the default stages, as new academies do from `tenants.services`."""

from django.db import migrations

STAGES = [
    ("New", "open"),
    ("Contacted", "open"),
    ("Interested", "open"),
    ("Visit or demo", "open"),
    ("Joined", "won"),
    ("Lost", "lost"),
]


def forwards(apps, schema_editor):
    Academy = apps.get_model("tenants", "Academy")
    Stage = apps.get_model("crm", "Stage")
    have = set(Stage._base_manager.values_list("academy_id", flat=True))
    Stage._base_manager.bulk_create(
        Stage(academy_id=pk, name=name, kind=kind, order=n)
        for pk in Academy._base_manager.exclude(pk__in=have).values_list("pk", flat=True)
        for n, (name, kind) in enumerate(STAGES, start=1)
    )


class Migration(migrations.Migration):
    dependencies = [("crm", "0001_initial")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
