import logging
from smtplib import SMTPException

from celery import shared_task
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string

logger = logging.getLogger(__name__)


@shared_task(
    autoretry_for=(SMTPException, OSError), retry_backoff=True, retry_jitter=True, max_retries=5
)
def send_email(to: str, subject: str, heading: str, body: str, button: str = "", url: str = ""):
    """Send one branded email. `body` is plain text; blank lines separate paragraphs."""
    context = {
        "heading": heading,
        "paragraphs": [p for p in body.split("\n\n") if p.strip()],
        "button": button,
        "url": url,
    }
    text = "\n\n".join([heading, body, f"{button}: {url}" if url else ""]).strip()
    message = EmailMultiAlternatives(subject, text, settings.DEFAULT_FROM_EMAIL, [to])
    message.attach_alternative(render_to_string("emails/base.html", context), "text/html")
    message.send()
    logger.info("email sent: %s", subject)
