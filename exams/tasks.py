from decimal import Decimal
from zoneinfo import ZoneInfo

from celery import shared_task
from django.conf import settings
from django.utils import timezone
from django.utils.formats import date_format

from common.tasks import send_email
from exams.models import Attempt


def _when(dt, academy) -> str:
    if not dt:
        return ""
    local_dt = timezone.localtime(dt, ZoneInfo(academy.timezone))
    return date_format(local_dt, "j M Y, g:i A")


def _fmt_marks(value: Decimal | None) -> str:
    if value is None:
        return "0"
    formatted = f"{value:.2f}".rstrip("0").rstrip(".")
    return formatted or "0"


def _exam_url(attempt: Attempt) -> str:
    exam = attempt.exam
    return f"{settings.WEB_URL}/learn/{exam.course.public_id}/exams/{exam.public_id}"


def _attempt_url(attempt: Attempt) -> str:
    return f"{settings.WEB_URL}/learn/{attempt.exam.course.public_id}/attempts/{attempt.public_id}"


def _get_attempt(attempt_id: int) -> Attempt | None:
    return (
        Attempt.objects.all_tenants()
        .select_related("exam__course", "enrollment__student__user", "academy")
        .filter(pk=attempt_id)
        .first()
    )


@shared_task
def send_exam_reminder(attempt_id: int) -> None:
    """Send the 10-minute-before-exam reminder email."""
    a = _get_attempt(attempt_id)
    if a is None or a.status != Attempt.Status.APPROVED:
        return
    user = a.enrollment.student.user
    opens = _when(a.opens_at, a.academy)
    closes = _when(a.closes_at, a.academy)
    subject = f"Reminder: {a.exam.title} starts soon"
    heading = "Your exam starts soon"
    body = (
        f"Hi {user.get_short_name()},\n\n"
        f'Your exam "{a.exam.title}" for {a.exam.course.title} is scheduled for {opens}.\n\n'
        f"Please start within 30 minutes of the scheduled time (before {closes}). "
        f"Once you begin, you will have {a.exam.duration_minutes} minutes to complete it."
    )
    send_email.delay(user.email, subject, heading, body, "Open exam", _exam_url(a))


@shared_task
def send_after_exam_email(attempt_id: int) -> None:
    """Send post-exam email when an exam is submitted or marked."""
    a = _get_attempt(attempt_id)
    if a is None:
        return
    user = a.enrollment.student.user
    if a.status == Attempt.Status.MARKED:
        outcome = "passed" if a.passed else "not passed"
        subject = f"Exam completed: {a.exam.title}"
        heading = f"Your result for {a.exam.title}"
        body = (
            f"Hi {user.get_short_name()},\n\n"
            f'Your exam "{a.exam.title}" for {a.exam.course.title} is complete.\n\n'
            f"Score: {_fmt_marks(a.score)} of {_fmt_marks(a.max_score)} marks "
            f"({a.percent}% — {outcome})."
        )
        send_email.delay(user.email, subject, heading, body, "View your answers", _attempt_url(a))
    elif a.status == Attempt.Status.SUBMITTED:
        subject = f"Exam submitted: {a.exam.title}"
        heading = f"You submitted {a.exam.title}"
        body = (
            f"Hi {user.get_short_name()},\n\n"
            f'Your answers for "{a.exam.title}" in {a.exam.course.title} have been handed in.\n\n'
            "Your written answers are being marked. We will email you once your result is ready."
        )
        send_email.delay(user.email, subject, heading, body, "View exam", _exam_url(a))


@shared_task
def send_missed_exam_email(attempt_id: int) -> None:
    """Send follow-up email when a student misses the 30-minute start window."""
    a = _get_attempt(attempt_id)
    if a is None or a.status != Attempt.Status.MISSED:
        return
    user = a.enrollment.student.user
    opens = _when(a.opens_at, a.academy)
    closes = _when(a.closes_at, a.academy)
    subject = f"Exam missed: {a.exam.title}"
    heading = f"You missed {a.exam.title}"
    body = (
        f"Hi {user.get_short_name()},\n\n"
        f'You did not start "{a.exam.title}" for {a.exam.course.title} within 30 minutes of '
        f"the scheduled time ({opens} – {closes}).\n\n"
        "You can request a reschedule on the exam page. Reschedule requests require approval "
        "from your academy."
    )
    send_email.delay(user.email, subject, heading, body, "Request reschedule", _exam_url(a))


@shared_task
def send_reschedule_decision_email(attempt_id: int) -> None:
    """Notify a student when a trainer approves or declines their reschedule request."""
    a = _get_attempt(attempt_id)
    if a is None:
        return
    user = a.enrollment.student.user
    if a.status == Attempt.Status.APPROVED:
        opens = _when(a.opens_at, a.academy)
        closes = _when(a.closes_at, a.academy)
        subject = f"Reschedule approved: {a.exam.title}"
        heading = "Your exam reschedule was approved"
        reply_line = f"\n\nNote from your trainer: {a.reply}" if a.reply else ""
        body = (
            f"Hi {user.get_short_name()},\n\n"
            f'Your reschedule request for "{a.exam.title}" in {a.exam.course.title} '
            f"has been approved.\n\n"
            f"New time: {opens}. Start within 30 minutes (before {closes}).{reply_line}"
        )
        send_email.delay(user.email, subject, heading, body, "Open exam", _exam_url(a))
    elif a.status == Attempt.Status.DECLINED:
        subject = f"Reschedule declined: {a.exam.title}"
        heading = "Your exam reschedule was declined"
        reply_line = f"\n\nReason: {a.reply}" if a.reply else ""
        body = (
            f"Hi {user.get_short_name()},\n\n"
            f'Your reschedule request for "{a.exam.title}" in {a.exam.course.title} '
            f"was declined.{reply_line}\n\n"
            "You can submit another reschedule request with a new time."
        )
        send_email.delay(user.email, subject, heading, body, "Request another time", _exam_url(a))


@shared_task
def process_exam_schedule() -> dict[str, int]:
    """Periodic task: send 10-min reminders, submit overdue exams, mark missed attempts."""
    from exams import services

    return {
        "reminders": services.send_due_reminders(all_tenants=True),
        "submitted": services.submit_overdue(all_tenants=True),
        "missed": services.mark_missed_attempts(all_tenants=True),
    }
