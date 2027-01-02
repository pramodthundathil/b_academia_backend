from celery import shared_task


@shared_task
def send_daily_reminders() -> int:
    """Every hour: for the academies where it is morning."""
    from hr.daily import run

    return run()
