from celery import shared_task


@shared_task
def send_follow_up_reminders() -> int:
    """Every minute: follow-ups whose time has come."""
    from crm.services import send_due_reminders

    return send_due_reminders()


@shared_task
def fetch_meta_leads() -> int:
    """When Meta tells us of a lead, and every minute for those that failed."""
    from crm.meta_leads import fetch_waiting

    return fetch_waiting()


@shared_task
def deliver_whatsapp(message_id: int) -> bool:
    from crm.whatsapp import deliver

    return deliver(message_id)


@shared_task
def deliver_waiting_whatsapp() -> int:
    """Every minute: messages whose own task got lost."""
    from crm.whatsapp import deliver_waiting

    return deliver_waiting()
