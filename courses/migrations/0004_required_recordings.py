from django.db import migrations


def forwards(apps, schema_editor):
    """Recordings must be watched to finish a topic, unless the trainer says otherwise."""
    apps.get_model("courses", "Material").objects.filter(kind="recording").update(is_required=True)


class Migration(migrations.Migration):
    dependencies = [("courses", "0003_topics")]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
