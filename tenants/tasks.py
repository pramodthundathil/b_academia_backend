from celery import shared_task
from django.core.management import call_command


@shared_task
def run_subscription_lifecycle() -> None:
    from tenants.services import run_lifecycle

    run_lifecycle()


@shared_task
def expire_enrollments() -> None:
    from courses.services import clear_unfinished_uploads
    from enrollments.services import expire_enrollments as expire

    expire()
    clear_unfinished_uploads()
    call_command("flushexpiredtokens")  # old sign-in tokens
