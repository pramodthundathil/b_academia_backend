import os

from celery import Celery

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "b_accademia.settings.dev")

app = Celery("b_accademia")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()
