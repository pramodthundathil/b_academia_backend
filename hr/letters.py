"""Letters such as an offer or an experience letter, from the academy's own words."""

from datetime import date
from html import escape

from django.db import transaction
from django.db.models import Max

from common import audit, richtext
from common.exceptions import BusinessError
from hr.models import Employee, HrSettings, Letter, LetterTemplate
from hr.payroll import salary_in
from hr.rules import tell_employee, today
from rbac.models import Membership

WORDS = [
    "name", "code", "job_title", "department", "employment", "joined_on", "confirmed_on",
    "left_on", "salary", "academy", "today",
]  # fmt: skip
BLANK = "__________"


def _day(day: date | None) -> str:
    return f"{day:%-d %B %Y}" if day else BLANK


def fill(template: LetterTemplate, employee: Employee, *, with_salary: bool) -> str:
    """The salary stays blank for a writer who may not see it."""
    now = today(employee.academy)
    gross = BLANK
    if with_salary and (found := salary_in(now.replace(day=1), [employee]).get(employee.pk)):
        parts = [x.amount for x in found.lines.all() if x.component.kind == "earning"]
        gross = f"₹{sum(parts):,.2f}"
    words = {
        "name": employee.name, "code": employee.code, "job_title": employee.job_title or BLANK,
        "department": employee.department.name if employee.department else BLANK,
        "employment": employee.get_type_display().lower(), "joined_on": _day(employee.joined_on),
        "confirmed_on": _day(employee.confirmed_on), "left_on": _day(employee.left_on),
        "salary": gross, "academy": employee.academy.name, "today": _day(now),
    }  # fmt: skip
    body = template.body
    for word, value in words.items():
        body = body.replace("{" + word + "}", escape(value))
    return body


@transaction.atomic
def write(employee: Employee, *, actor: Membership, title: str, body: str, day: date) -> Letter:
    if not richtext.has_text(body):
        raise BusinessError("The letter is empty.")
    HrSettings.objects.select_for_update().get(academy=employee.academy)  # one number at a time
    last = Letter.objects.aggregate(n=Max("number"))["n"] or 0
    letter = Letter.objects.create(
        academy=employee.academy, employee=employee, number=last + 1, title=title, body=body,
        day=day, by_user=actor.user,
    )  # fmt: skip
    audit.record(
        "letter.written", letter, actor=actor.user, academy=employee.academy,
        after={"employee": str(employee)},
    )  # fmt: skip
    tell_employee(
        employee, title=f"{title} from {employee.academy.name}",
        body=f"Your {title.lower()} is ready.",
        link=f"/my-hr/letters/{letter.public_id}", button="View letter",
    )  # fmt: skip
    return letter
