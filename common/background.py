from concurrent.futures import ThreadPoolExecutor

from django.conf import settings
from django.db import connections

_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="background")


def run_in_background(task, *args) -> None:
    """Queue a Celery task. Without Redis it runs on a thread, so the request never waits."""
    if settings.BACKGROUND_THREADS:
        _pool.submit(_run, task, args)
    else:
        task.delay(*args)


def _run(task, args) -> None:
    try:
        task.apply(args=args)  # Celery logs any failure
    finally:
        connections.close_all()
