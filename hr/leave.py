"""Leave, holidays and daily attendance."""

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from common import audit
from common.exceptions import BusinessError
from hr import approvals
from hr.models import (
    Approval,
    Attendance,
    Employee,
    Holiday,
    HrSettings,
    LeaveAllowance,
    LeaveRequest,
    LeaveType,
    Payroll,
)
from hr.pay import month_end
from hr.rules import (
    CLOSED,
    hold,
    not_own,
    settings_of,
    tell_employee,
    today,
)
from rbac.models import Membership

HALF, ONE, ZERO = Decimal("0.5"), Decimal(1), Decimal(0)
S = LeaveRequest.Status
DECIDE = "staff_leave.decide"


def leave_year(rules: HrSettings, day: date) -> int:
    return day.year if day.month >= rules.leave_year_month else day.year - 1


def year_start(rules: HrSettings, year: int) -> date:
    return date(year, rules.leave_year_month, 1)


def working_days(rules: HrSettings, first: date, last: date) -> list[date]:
    """Without the weekly offs and holidays."""
    holidays = set(Holiday.objects.filter(day__range=(first, last)).values_list("day", flat=True))
    days = (first + timedelta(days=n) for n in range((last - first).days + 1))
    return [d for d in days if d.weekday() not in rules.week_off and d not in holidays]


def _granted(rules: HrSettings, type: LeaveType, employee: Employee, year: int) -> Decimal:
    """A full year's days, or a part for someone who joins later in it, in half days."""
    start, joined = year_start(rules, year), employee.joined_on
    if joined <= start:
        return type.days_a_year
    if joined >= year_start(rules, year + 1):
        return ZERO
    months = 12 - ((joined.year - start.year) * 12 + joined.month - start.month)
    return (type.days_a_year * months / 12 * 2).quantize(ONE) / 2


def balances(employee: Employee, year: int, rules: HrSettings, types=None) -> list[dict]:
    """What someone has, has taken and has left of each paid leave. Unused days carry over as far
    as the type allows, counted from the year they came into HR."""
    zone = ZoneInfo(employee.academy.timezone)
    added = timezone.localtime(employee.created_at, zone).date()
    first = min(year, max(leave_year(rules, employee.joined_on), leave_year(rules, added)))
    if types is None:
        types = LeaveType.objects.filter(is_paid=True, is_active=True)
    rows = {
        (r.type_id, r.year): r
        for r in LeaveAllowance.objects.filter(employee=employee, year__range=(first, year))
    }
    used: dict = defaultdict(lambda: {S.APPROVED: ZERO, S.REQUESTED: ZERO})
    for type_id, y, status, days in (
        LeaveRequest.objects.filter(employee=employee, year__range=(first, year))
        .filter(status__in=[S.APPROVED, S.REQUESTED])
        .order_by()
        .values_list("type", "year", "status")
        .annotate(Sum("days"))
    ):
        used[type_id, y][status] = days
    found = []
    for type in types:
        left = ZERO
        for y in range(first, year + 1):
            row = rows.get((type.pk, y))
            carried = row.carried if row else min(type.carry_most, max(left, ZERO))
            granted = row.granted if row else _granted(rules, type, employee, y)
            adjusted = row.adjusted if row else ZERO
            taken, waiting = used[type.pk, y][S.APPROVED], used[type.pk, y][S.REQUESTED]
            left = granted + carried + adjusted - taken
        found.append(
            {
                "type": type, "year": year, "granted": granted, "carried": carried,
                "adjusted": adjusted, "taken": taken, "waiting": waiting, "left": left,
                "note": row.note if row else "",
            }
        )  # fmt: skip
    return found


def _settle(employee: Employee, type: LeaveType, year: int, rules: HrSettings) -> LeaveAllowance:
    """Write a year down as it is now, so later changes to the type do not touch it."""
    row = LeaveAllowance.objects.filter(employee=employee, type=type, year=year).first()
    if row is None:
        [now] = balances(employee, year, rules, [type])
        row = LeaveAllowance.objects.create(
            academy_id=employee.academy_id, employee=employee, type=type, year=year,
            granted=now["granted"], carried=now["carried"],
        )  # fmt: skip
    return row


@transaction.atomic
def adjust(
    employee: Employee, *, actor: Membership, type: LeaveType, year: int, days: Decimal, note: str
) -> None:
    """Add or take away days, such as leave left over from before HR was here."""
    employee = hold(employee)
    not_own(employee, actor, DECIDE)
    if not type.is_paid:
        raise BusinessError("Unpaid leave has no balance.")
    row = _settle(employee, type, year, settings_of(employee.academy))
    row.adjusted, row.note = row.adjusted + days, note
    row.save()
    audit.record(
        "leave.adjusted", employee, actor=actor.user, academy=employee.academy, reason=note,
        after={"leave": type.name, "year": year, "days": days},
    )  # fmt: skip


@transaction.atomic
def save_type(type: LeaveType, *, actor: Membership) -> LeaveType:
    """Changing the days a year changes this year and later ones. What was carried into this year
    stays as it was."""
    if type.pk:
        old = LeaveType.objects.select_for_update().get(pk=type.pk)
        if old.is_paid != type.is_paid and old.requests.exists():
            raise BusinessError("This leave has been used, so paid or unpaid cannot change now.")
        if old.is_paid and (old.days_a_year, old.carry_most) != (type.days_a_year, type.carry_most):
            rules = settings_of(type.academy)
            year = leave_year(rules, today(type.academy))
            rows = []
            for employee in Employee.objects.filter(left_on=None).select_related("academy"):
                row = _settle(employee, old, year, rules)
                row.granted = _granted(rules, type, employee, year)
                rows.append(row)
            LeaveAllowance.objects.bulk_update(rows, ["granted"])
    return audit.save_and_record(
        type, "leave_type", ["name", "is_paid", "days_a_year", "carry_most", "is_active"],
        actor=actor.user,
    )  # fmt: skip


# --- requests -------------------------------------------------------------------------
def _check_balance(request: LeaveRequest, rules: HrSettings) -> None:
    if not request.type.is_paid:
        return
    [now] = balances(request.employee, request.year, rules, [request.type])
    spare = now["left"] - now["waiting"]
    if request.pk:  # it is among those waiting
        spare += request.days
    if request.days > spare:
        raise BusinessError(
            f"Only {max(spare, ZERO).normalize():f} days of {request.type.name.lower()} are left, "
            f"and this needs {request.days.normalize():f}."
        )


def _check_payroll(request: LeaveRequest) -> None:
    """A month that is approved has its pay fixed, so leave that changes pay must come before."""
    closed = [
        (max(request.first, m), min(request.last, month_end(m)))
        for m in Payroll.objects.filter(
            status__in=CLOSED, month__lte=request.last, month__gt=request.first - timedelta(days=31)
        ).values_list("month", flat=True)
        if month_end(m) >= request.first
    ]
    for first, last in closed:
        absent = Attendance.objects.filter(
            employee=request.employee, day__range=(first, last)
        ).exclude(status=Attendance.Status.PRESENT)
        if not request.type.is_paid or absent.exists():
            raise BusinessError(
                f"The payroll for {first:%B %Y} is approved, and this would change it. "
                "Reopen that payroll first."
            )


@transaction.atomic
def request_leave(
    employee: Employee, *, actor: Membership, type: LeaveType, first: date, last: date,
    half_day: bool = False, reason: str = "", approve: bool = False,
) -> LeaveRequest:  # fmt: skip
    """`approve` is for HR entering leave on someone's behalf."""
    employee = hold(employee)
    rules = settings_of(employee.academy)
    if last < first:
        raise BusinessError("The last day is before the first.")
    if half_day and first != last:
        raise BusinessError("A half day is for one day only.")
    if first < employee.joined_on or (employee.left_on and last > employee.left_on):
        raise BusinessError("Those days are outside their time here.")
    year = leave_year(rules, first)
    if leave_year(rules, last) != year:
        raise BusinessError("This runs into the next leave year. Send one request for each year.")
    if not type.is_active:
        raise BusinessError("This leave is not used any more.")
    same_days = LeaveRequest.objects.filter(
        employee=employee, status__in=[S.REQUESTED, S.APPROVED], first__lte=last, last__gte=first
    )
    if same_days.exists():
        raise BusinessError("There is leave on some of those days already.")
    days = Decimal(len(working_days(rules, first, last)))
    if not days:
        raise BusinessError("Those days are weekly offs or holidays already.")
    request = LeaveRequest(
        academy=employee.academy, employee=employee, type=type, first=first, last=last,
        half_day=half_day, days=HALF if half_day else days, year=year, reason=reason,
    )  # fmt: skip
    _check_balance(request, rules)
    request.save()
    if approve:
        return decide(request, actor=actor, approve=True)
    unit = "day" if request.days <= 1 else "days"
    approvals.start(
        "leave", request.public_id, employee=employee, size=request.days,
        summary=f"{type.name}, {_span(request)} ({request.days.normalize():f} {unit})."
        + (f" {reason}" if reason else ""),
    )  # fmt: skip
    return request


def _span(r: LeaveRequest) -> str:
    if r.half_day:
        return f"half day on {r.first:%-d %b %Y}"
    if r.first == r.last:
        return f"{r.first:%-d %b %Y}"
    return f"{r.first:%-d %b} to {r.last:%-d %b %Y}"


def _held(request: LeaveRequest) -> LeaveRequest:
    hold(request.employee)
    rows = LeaveRequest.objects.select_related(
        "employee__membership__user", "employee__academy", "type"
    )
    return rows.get(pk=request.pk)


@transaction.atomic
def decide(
    request: LeaveRequest, *, actor: Membership, approve: bool, note: str = ""
) -> LeaveRequest:
    request = _held(request)
    if not Approval.objects.filter(source_id=request.public_id).exists():  # HR enters it
        not_own(request.employee, actor, DECIDE)
    if request.status != S.REQUESTED:
        raise BusinessError("This request has been decided already.")
    is_final, _ = approvals.act("leave", request.public_id, actor=actor, approve=approve, note=note)
    if not is_final:
        return request
    if approve:
        _check_balance(request, settings_of(request.employee.academy))
        _check_payroll(request)
    return _finish(request, S.APPROVED if approve else S.DECLINED, actor, note)


@transaction.atomic
def cancel(request: LeaveRequest, *, actor: Membership, note: str = "") -> LeaveRequest:
    """By the person while it waits or has not begun, or by HR at any time."""
    request = _held(request)
    is_own = request.employee.membership_id == actor.pk
    if request.status not in (S.REQUESTED, S.APPROVED):
        raise BusinessError("This request is closed already.")
    if request.status == S.APPROVED:
        if is_own and request.first <= today(request.employee.academy):
            not_own(request.employee, actor, DECIDE)
        _check_payroll(request)
    approvals.withdraw("leave", request.public_id, actor=actor)
    return _finish(request, S.CANCELLED, actor, note)


def _finish(request: LeaveRequest, status: str, actor: Membership, note: str) -> LeaveRequest:
    request.status, request.decision_note = status, note
    request.decided_by, request.decided_at = actor.user, timezone.now()
    request.save()
    employee = request.employee
    audit.record(
        f"leave.{status}", employee, actor=actor.user, academy=employee.academy, reason=note,
        after={"leave": request.type.name, "days": _span(request)},
    )  # fmt: skip
    if employee.membership_id != actor.pk:
        tell_employee(
            employee,
            title=f"Leave {status}: {_span(request)}",
            body=f"Your {request.type.name.lower()}, {_span(request)}, is {status}."
            + (f"\n\n{note}" if note else ""),
            link="/my-hr/leave",
            button="View leave",
        )
    return request


# --- attendance -------------------------------------------------------------------------
@transaction.atomic
def mark(
    academy, *, actor: Membership, day: date, rows: list[dict], is_approved: bool = False
) -> int:
    """Set the attendance of several people on one day. An empty status clears it."""
    if day > today(academy):
        raise BusinessError("That day has not come yet.")
    if Payroll.objects.filter(month=day.replace(day=1), status__in=CLOSED).exists():
        raise BusinessError(f"The payroll for {day:%B %Y} is approved. Reopen it first.")
    for row in rows:
        e = row["employee"]
        if day < e.joined_on or (e.left_on and day > e.left_on):
            raise BusinessError(f"{e.name} did not work here on that day.")
        if row["status"] != Attendance.Status.PRESENT and not is_approved:
            not_own(e, actor, "staff_attendance.manage")
    people = [r["employee"] for r in rows]
    before = dict(
        Attendance.objects.filter(day=day, employee__in=people).values_list("employee", "status")
    )
    Attendance.objects.filter(
        day=day, employee__in=[r["employee"] for r in rows if not r["status"]]
    ).delete()
    Attendance.objects.bulk_create(
        [
            Attendance(
                academy=academy, employee=r["employee"], day=day, status=r["status"],
                by_user=actor.user,
            )
            for r in rows
            if r["status"]
        ],
        update_conflicts=True,
        unique_fields=["employee", "day"],
        update_fields=["status", "by_user", "updated_at"],
    )  # fmt: skip
    changed = [r for r in rows if before.get(r["employee"].pk, "") != r["status"]]
    for r in changed:
        audit.record(
            "attendance.marked", r["employee"], actor=actor.user, academy=academy,
            before={"status": before.get(r["employee"].pk, "")},
            after={"day": day, "status": r["status"]},
        )  # fmt: skip
    return len(changed)


def _shift_times(shift, day: date, zone: ZoneInfo) -> tuple[datetime, datetime]:
    starts = datetime.combine(day, shift.starts, zone)
    ends = datetime.combine(day, shift.ends, zone)
    return starts, ends if ends > starts else ends + timedelta(days=1)


def _minutes(later: datetime, earlier: datetime) -> int:
    return max(0, int((later - earlier).total_seconds() // 60))


def _compare(row: Attendance) -> None:
    """How late and how early, by the shift of the person."""
    shift = row.employee.shift
    row.late = row.early = 0
    if shift is None or shift.is_flexible:
        return
    starts, ends = _shift_times(shift, row.day, ZoneInfo(row.employee.academy.timezone))
    if row.in_at:
        late = _minutes(row.in_at, starts)
        row.late = late if late > shift.grace else 0
    if row.out_at:
        row.early = _minutes(ends, row.out_at)


@transaction.atomic
def check_in(employee: Employee, *, place: str = "") -> Attendance:
    """The person says that they are at work. A second time the same day changes nothing."""
    employee = hold(employee)
    rules, now = settings_of(employee.academy), today(employee.academy)
    if not rules.check_in_on:
        raise BusinessError("Your academy does not use check-in.")
    if rules.check_in_place and not place:
        raise BusinessError("Allow your location first: your academy asks for it.")
    if now < employee.joined_on or (employee.left_on and now > employee.left_on):
        raise BusinessError("You do not work here today.")
    row = Attendance.objects.filter(employee=employee, day=now).first()
    if row and row.in_at:
        return row
    row = row or Attendance(academy=employee.academy, employee=employee, day=now)
    row.employee = employee
    row.status = row.status or Attendance.Status.PRESENT
    row.in_at, row.in_place = timezone.now(), place
    _compare(row)
    row.save()
    return row


@transaction.atomic
def check_out(employee: Employee, *, place: str = "") -> Attendance:
    """Also for a shift that began yesterday. A later check-out replaces an earlier one."""
    employee = hold(employee)
    now = today(employee.academy)
    shift = employee.shift
    runs_over = shift is not None and shift.ends <= shift.starts
    row = (
        Attendance.objects.filter(
            employee=employee, in_at__isnull=False, day__gte=now - timedelta(days=int(runs_over))
        )
        .order_by("-day")
        .first()
    )
    if row is None:
        raise BusinessError("Check in first.")
    if settings_of(employee.academy).check_in_place and not place:
        raise BusinessError("Allow your location first: your academy asks for it.")
    row.employee = employee
    row.out_at, row.out_place = timezone.now(), place
    _compare(row)
    row.save()
    return row


def correct(
    employee: Employee, *, actor: Membership, day: date, status: str, in_time=None, out_time=None
) -> None:
    """An approved correction. Must run in a transaction."""
    mark(
        employee.academy, actor=actor, day=day, rows=[{"employee": employee, "status": status}],
        is_approved=True,
    )  # fmt: skip
    row = Attendance.objects.select_related("employee__shift", "employee__academy").get(
        employee=employee, day=day
    )
    zone = ZoneInfo(employee.academy.timezone)
    if in_time:
        row.in_at = datetime.combine(day, in_time, zone)
    if out_time:
        out = datetime.combine(day, out_time, zone)
        row.out_at = out + timedelta(days=int(bool(row.in_at and out <= row.in_at)))
    _compare(row)
    row.save()


def month_of(employee: Employee, month: date) -> list[dict]:
    """Each day of a month, for a calendar."""
    month = month.replace(day=1)
    end, rules = month_end(month), settings_of(employee.academy)
    marked = {a.day: a for a in employee.attendance.filter(day__range=(month, end))}
    holidays = dict(Holiday.objects.filter(day__range=(month, end)).values_list("day", "name"))
    away = list(
        LeaveRequest.objects.filter(
            employee=employee, status=S.APPROVED, first__lte=end, last__gte=month
        ).select_related("type")
    )
    found = []
    for n in range(end.day):
        day = month + timedelta(days=n)
        a = marked.get(day)
        on = next((r for r in away if r.first <= day <= r.last), None)
        found.append(
            {
                "day": day, "status": a.status if a else "", "in_at": a and a.in_at,
                "out_at": a and a.out_at, "late": a.late if a else 0, "early": a.early if a else 0,
                "leave": on.type.name if on else "", "half_leave": bool(on and on.half_day),
                "holiday": holidays.get(day, ""), "is_off": day.weekday() in rules.week_off,
            }
        )  # fmt: skip
    return found


def unpaid_days(rules: HrSettings, month: date, employees: list[Employee]) -> dict[int, Decimal]:
    """Days of the month each person is not paid for: unpaid leave, and absence without leave."""
    end = month_end(month)
    working = set(working_days(rules, month, end))
    away: dict = defaultdict(dict)  # employee -> day -> (part on leave, part of it unpaid)
    for r in LeaveRequest.objects.filter(
        employee__in=employees, status=S.APPROVED, first__lte=end, last__gte=month
    ).select_related("type"):
        part = HALF if r.half_day else ONE
        for day in working:
            if r.first <= day <= r.last:
                away[r.employee_id][day] = (part, ZERO if r.type.is_paid else part)
    missing = {Attendance.Status.ABSENT: ONE, Attendance.Status.HALF_DAY: HALF}
    absent = Attendance.objects.filter(
        employee__in=employees, day__range=(month, end), status__in=missing
    )
    for employee_id, day, status in absent.values_list("employee", "day", "status"):
        if day in working:
            leave, unpaid = away[employee_id].get(day, (ZERO, ZERO))
            away[employee_id][day] = (leave, unpaid + max(missing[status] - leave, ZERO))
    found = {}
    for e in employees:
        found[e.pk] = sum(
            (
                unpaid
                for day, (_, unpaid) in away[e.pk].items()
                if e.joined_on <= day and not (e.left_on and day > e.left_on)
            ),
            ZERO,
        )
    return found
