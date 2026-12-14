"""Course > Subject > Lesson > Topic (docs/11).

The old tree had the same depth (Subject > Module > Lesson), so it is renamed in place: every
module becomes a lesson, every lesson becomes a topic, and all uploads stay where they were.
"""

import django.db.models.deletion
from django.db import migrations, models


def published():
    return models.BooleanField(default=True)


class Migration(migrations.Migration):
    dependencies = [("courses", "0002_material")]

    operations = [
        migrations.RemoveIndex("Material", name="courses_mat_lesson__ecb6a8_idx"),
        migrations.RenameModel("Lesson", "Topic"),
        migrations.RenameModel("Module", "Lesson"),
        migrations.RenameField("Topic", "module", "lesson"),
        migrations.RenameField("Topic", "required_for_completion", "is_required"),
        migrations.RenameField("Material", "lesson", "topic"),
        migrations.RemoveField("Topic", "type"),
        migrations.RemoveField("Topic", "is_preview"),
        migrations.AlterField(
            "Lesson",
            "subject",
            models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="lessons",
                to="courses.subject",
            ),
        ),
        migrations.AlterField(
            "Topic",
            "lesson",
            models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="topics",
                to="courses.lesson",
            ),
        ),
        migrations.AlterField(
            "Material",
            "topic",
            models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="materials",
                to="courses.topic",
            ),
        ),
        migrations.AddIndex(
            "Material",
            models.Index(
                fields=["topic", "ready", "created_at"], name="courses_mat_topic_i_5f631e_idx"
            ),
        ),
        migrations.AddField("Subject", "description", models.TextField(blank=True, max_length=1000, default=""), preserve_default=False),
        migrations.AddField("Subject", "is_published", published()),
        migrations.AddField("Subject", "is_sequential", models.BooleanField(default=True)),
        migrations.AddField("Lesson", "description", models.TextField(blank=True, max_length=5000, default=""), preserve_default=False),
        migrations.AddField("Lesson", "is_published", published()),
        migrations.AddField("Topic", "description", models.TextField(blank=True, max_length=10000, default=""), preserve_default=False),
        migrations.AddField("Topic", "is_published", published()),
        migrations.AddField("Material", "description", models.TextField(blank=True, max_length=5000, default=""), preserve_default=False),
        migrations.AddField("Material", "is_required", models.BooleanField(default=False)),
        migrations.AddField("Material", "duration_seconds", models.PositiveIntegerField(default=0)),
        migrations.AddField(
            "Material",
            "related_video",
            models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="courses.material",
            ),
        ),
    ]
