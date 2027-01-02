"""What people ask for besides leave and expenses, and what an approval then does."""

from datetime import date, time, timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from common import audit
from common.exceptions import BusinessError
from hr import approvals, leave, loans, people
from hr.models import Attendance, Employee, RequestKind, StaffRequest
from hr.pay import paise
from hr.payroll import salary_in, wages_of
from hr.rules import hold, open_month, settings_of, tell_employee, today
from rbac.models import Membership

K, S = RequestKind, StaffRequest.Status
# What each kind needs, and the rest that it can have.
NEEDS = {
    K.LOAN: ["amount", "months", "day"],
    K.ATTENDANCE: ["day", "status", "reason"],
    K.OVERTIME: ["day", "hours", "reason"],
    K.PROFILE: ["changes"],
    K.RESIGNATION: ["day", "reason"],
    K.OTHER: ["topic", "reason"],
}
# What someone may ask to change about themselves. Membership of PF and ESI is for HR.
CHANGEABLE = [f for f in people.PRIVATE if f not in (
    "pf_member", "pf_on_full_wage", "eps_member", "esi_member")]  # fmt: skip


def missing(kind: str, data: dict) -> list[str]:
    return [f for f in NEEDS[kind] if data.get(f) in (None, "", {})]


def summary(r: StaffRequest, *, with_reason: bool = True) -> str:
    day = f"{r.day:%-d %b %Y}" if r.day else ""
    text = {
        K.LOAN: lambda: f"₹{r.amount:,.2f}, back in {r.months} months from {r.day:%B %Y}.",
        K.ATTENDANCE: lambda: f"{day}: {Attendance.Status(r.data['status']).label.lower()}.",
        K.OVERTIME: lambda: f"{r.hours.normalize():f} hours on {day}.",
        # Only which, not what: this also goes out by email.
        K.PROFILE: lambda: (
            "New "
            + ", ".join(Employee._meta.get_field(f).verbose_name for f in r.data["changes"])
            + "."
        ),
        K.RESIGNATION: lambda: f"Last day {day}.",
        K.OTHER: lambda: f"{r.data['topic']}.",
    }[r.kind]()
    return f"{text} {r.reason}".strip() if with_reason else text


def _check(r: StaffRequest) -> None:
    """Called when it is sent, and again before it takes effect."""
    e, now = r.employee, today(r.employee.academy)
    if r.kind in (K.ATTENDANCE, K.OVERTIME):
        if r.day > now:
            raise BusinessError("That day has not come yet.")
        if r.day < e.joined_on or (e.left_on and r.day > e.left_on):
            raise BusinessError("That day is outside their time here.")
    if r.kind == K.OVERTIME and not 0 < r.hours <= 16:
        raise BusinessError("Enter up to 16 hours for one day.")
    if r.kind == K.RESIGNATION:
        if e.left_on:
            raise BusinessError("The last day is set already.")
        if r.day < e.joined_on:
            raise BusinessError("The last day is before the first.")
    if r.kind == K.LOAN:
        if e.left_on:
            raise BusinessError("Someone who leaves cannot take a loan.")
        if not 1 <= r.months <= 60:
            raise BusinessError("It can be paid back in 1 to 60 months.")
        if r.day < now.replace(day=1):
            raise BusinessError("The first month to pay back is over already.")


@transaction.atomic
def send(employee: Employee, *, actor: Membership, kind: str, reason: str = "", **data):
    employee = hold(employee)
    extra = {k: data.pop(k) for k in ("status", "in_time", "out_time", "changes", "topic")
             if data.get(k)}  # fmt: skip
    extra = {k: v.isoformat() if isinstance(v, time) else v for k, v in extra.items()}
    if kind == K.LOAN and data.get("day"):
        data["day"] = data["day"].replace(day=1)
    request = StaffRequest(
        academy=employee.academy, employee=employee, kind=kind, reason=reason, data=extra, **data
    )
    _check(request)
    waiting = StaffRequest.objects.filter(employee=employee, kind=kind, status=S.REQUESTED)
    if kind in (K.RESIGNATION, K.PROFILE) and waiting.exists():
        raise BusinessError("You have sent this already, and it is still waiting.")
    if kind in (K.ATTENDANCE, K.OVERTIME):
        same = StaffRequest.objects.filter(
            employee=employee, kind=kind, day=request.day, status__in=[S.REQUESTED, S.APPROVED]
        )
        if (same if kind == K.OVERTIME else same.filter(status=S.REQUESTED)).exists():
            raise BusinessError("You have asked about that day already.")
    request.save()
    approvals.start(
        kind, request.public_id, employee=employee, summary=summary(request),
        size=request.amount if kind == K.LOAN else request.hours,
    )  # fmt: skip
    return request


def _held(request: StaffRequest) -> StaffRequest:
    hold(request.employee)
    return StaffRequest.objects.select_related(
        "employee__membership__user", "employee__academy"
    ).get(pk=request.pk)


@transaction.atomic
def decide(
    request: StaffRequest, *, actor: Membership, approve: bool, note: str = "", **terms
) -> StaffRequest:
    """`terms` can lower the amount or move the day."""
    request = _held(request)
    if request.status != S.REQUESTED:
        raise BusinessError("This request has been decided already.")
    terms = {k: str(v) for k, v in terms.items() if v is not None}
    is_final, terms = approvals.act(
        request.kind, request.public_id, actor=actor, approve=approve, note=note, terms=terms
    )
    if not is_final:
        return request
    request.status = S.APPROVED if approve else S.DECLINED
    request.decision_note, request.decided_by = note, actor.user
    request.decided_at = timezone.now()
    if approve:
        if "amount" in terms and request.kind == K.LOAN:
            request.amount = Decimal(terms["amount"])
        if "months" in terms and request.kind == K.LOAN:
            request.months = int(terms["months"])
        if "day" in terms and request.kind == K.RESIGNATION:
            request.day = date.fromisoformat(terms["day"])
        _check(request)
        EFFECTS[request.kind](request, actor)
        if request.kind == K.PROFILE:  # the record has it now, so it is kept in one place only
            request.data = {"changes": dict.fromkeys(request.data["changes"], "")}
    request.save()
    what = request.get_status_display().lower()
    audit.record(
        f"request.{request.status}", request, actor=actor.user, academy=request.academy,
        reason=note, after={"kind": request.kind, "employee": str(request.employee)},
    )  # fmt: skip
    if request.employee.membership_id != actor.pk:
        tell_employee(
            request.employee,
            title=f"{request.get_kind_display()}: {what}",
            body=summary(request) + (f"\n\n{note}" if note else ""),
            link="/my-hr/requests",
            button="View request",
        )
    return request


@transaction.atomic
def withdraw(request: StaffRequest, *, actor: Membership) -> StaffRequest:
    request = _held(request)
    if request.status != S.REQUESTED:
        raise BusinessError("This request has been decided already.")
    request.status = S.CANCELLED
    if request.kind == K.PROFILE:
        request.data = {"changes": dict.fromkeys(request.data["changes"], "")}
    request.save()
    approvals.withdraw(request.kind, request.public_id, actor=actor)
    return request


# --- what an approval does ---------------------------
def _loan(r: StaffRequest, actor: Membership) -> None:
    loans.grant(
        r.employee, actor=actor, amount=r.amount, months=r.months, starts_on=r.day,
        note=r.reason[:300], request=r,
    )  # fmt: skip


def _attendance(r: StaffRequest, actor: Membership) -> None:
    times = {k: time.fromisoformat(r.data[k]) for k in ("in_time", "out_time") if r.data.get(k)}
    leave.correct(r.employee, actor=actor, day=r.day, status=r.data["status"], **times)


def hour_pay(employee: Employee, day: date) -> Decimal:
    """The monthly wages (as for gratuity) over 26 days of work."""
    rules = settings_of(employee.academy)
    wages = wages_of(salary_in(day.replace(day=1), [employee]).get(employee.pk), rules)
    if not wages:
        raise BusinessError(f"{employee.name} had no salary then. Set it first.")
    return wages / 26 / rules.hours_a_day


def _overtime(r: StaffRequest, actor: Membership) -> None:
    times = settings_of(r.academy).overtime_times
    loans.add_extra(
        r.employee, actor=actor, month=open_month(r.employee, r.day), kind="earning",
        name=f"Overtime, {r.day:%-d %b}",
        amount=paise(hour_pay(r.employee, r.day) * r.hours * times),
    )  # fmt: skip


def _profile(r: StaffRequest, actor: Membership) -> None:
    found = {k: Employee._meta.get_field(k).to_python(v) for k, v in r.data["changes"].items()}
    people.update_private(r.employee, actor=actor, is_approved=True, **found)


def _resignation(r: StaffRequest, actor: Membership) -> None:
    people.record_exit(
        r.employee, actor=actor, left_on=r.day, exit_reason="resigned", exit_note=r.reason[:300],
        is_approved=True,
    )  # fmt: skip


EFFECTS = {
    K.LOAN: _loan,
    K.ATTENDANCE: _attendance,
    K.OVERTIME: _overtime,
    K.PROFILE: _profile,
    K.RESIGNATION: _resignation,
    K.OTHER: lambda r, actor: None,
}


def notice_ends(academy) -> date:
    return today(academy) + timedelta(days=settings_of(academy).notice_days)
