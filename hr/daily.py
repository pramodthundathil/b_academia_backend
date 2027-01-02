"""What is told each morning: requests that still wait, and what is about to end."""

from datetime import timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from common.context import tenant_context
from hr import approvals
from hr.models import Employee, EmployeeDocument, HrSettings
from hr.rules import tell_hr, today
from tenants.models import Academy

MORNING = 9
AHEAD = (30, 7, 0)  # days before, so that each is told three times


def run() -> int:
    """Every hour. Each academy is told once a day, in its own morning."""
    done = 0
    for academy in Academy.objects.filter(status__in=["trial", "active", "past_due"]):
        if timezone.localtime(timezone.now(), ZoneInfo(academy.timezone)).hour < MORNING:
            continue
        with tenant_context(academy.pk), transaction.atomic():
            now = today(academy)
            rules = HrSettings.objects.select_for_update().filter(academy=academy).first()
            if rules is None or rules.told_on == now:
                continue
            rules.told_on = now
            rules.save(update_fields=["told_on", "updated_at"])
            if rules.remind_days:
                approvals.remind(academy, rules.remind_days)
            _ending(academy, now)
            done += 1
    return done


def _ending(academy, now) -> None:
    days = [now + timedelta(days=n) for n in AHEAD]
    here = Employee.objects.filter(left_on=None).select_related("membership__user")
    for field, what in (("probation_ends_on", "probation"), ("contract_ends_on", "contract")):
        people = here.filter(**{f"{field}__in": days})
        if field == "probation_ends_on":
            people = people.filter(confirmed_on=None)
        for e in people:
            tell_hr(
                academy, "staff.update", title=f"{e.name}: {what} ends",
                body=f"Their {what} ends on {getattr(e, field):%-d %b %Y}.",
                link=f"/hr/employees/{e.public_id}",
            )  # fmt: skip
    papers = EmployeeDocument.objects.filter(expires_on__in=days, employee__left_on=None)
    for d in papers.select_related("employee__membership__user"):
        tell_hr(
            academy, "employee.view_private", title=f"{d.employee.name}: document expires",
            body=f"{d.title or d.get_kind_display()} expires on {d.expires_on:%-d %b %Y}.",
            link=f"/hr/employees/{d.employee.public_id}?tab=documents",
        )  # fmt: skip
