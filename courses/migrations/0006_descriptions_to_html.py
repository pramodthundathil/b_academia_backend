"""Descriptions typed before the formatted-text editor become simple HTML paragraphs."""

import html
import re

from django.db import migrations
from django.utils.html import linebreaks

MODELS = ("Subject", "Lesson", "Topic")


def _convert(apps, change):
    for name in MODELS:
        model = apps.get_model("courses", name)
        for row in model._base_manager.exclude(description="").iterator():
            model._base_manager.filter(pk=row.pk).update(description=change(row.description))


def forwards(apps, schema_editor):
    _convert(apps, lambda text: linebreaks(text, autoescape=True))


def _plain(text: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", text)
    text = re.sub(r"</(p|h\d|li|tr)>\s*", "\n\n", text)
    return html.unescape(re.sub(r"<[^>]+>", "", text)).strip()


def backwards(apps, schema_editor):
    _convert(apps, _plain)


class Migration(migrations.Migration):
    dependencies = [("courses", "0005_rich_text")]
    operations = [migrations.RunPython(forwards, backwards)]
