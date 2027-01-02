"""Numbers about the staff over the last twelve months."""

from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Count, F, Q, Sum
from django.db.models.functions import TruncMonth

from common.dates import add_months
from hr.models import Attendance, Employee, LeaveRequest, Payslip
from hr.pay import month_end
from hr.rules import CLOSED, today
from hr.selectors import working

MONTHS = 12


def _by_month(rows, field: str, value) -> dict[date, object]:
    found = rows.order_by().annotate(m=TruncMonth(field)).values("m").annotate(v=value)
    return {r["m"]: r["v"] for r in found}


def overview(academy, can) -> dict:
    now = today(academy)
    months = [add_months(now.replace(day=1), n - MONTHS + 1) for n in range(MONTHS)]
    first, last = months[0], month_end(months[-1])
    within = (first, last)

    joined = _by_month(
        Employee.objects.filter(joined_on__range=(first, now)), "joined_on", Count("pk")
    )
    left = _by_month(Employee.objects.filter(left_on__range=(first, now)), "left_on", Count("pk"))
    people = Employee.objects.filter(joined_on__lt=first).filter(
        Q(left_on=None) | Q(left_on__gte=first)
    )
    count, rows = people.count(), []
    for m in months:
        count += joined.get(m, 0) - left.get(m, 0)
        rows.append(
            {"month": m, "joined": joined.get(m, 0), "left": left.get(m, 0), "people": count}
        )
    average = sum(r["people"] for r in rows) / len(rows)
    here = Employee.objects.filter(working(now), joined_on__lte=now)
    data = {
        "months": rows,
        "active": here.count(),
        "inactive": Employee.objects.filter(left_on__lt=now).count(),
        "turnover": round(100 * sum(left.values()) / average, 1) if average else 0,
        "types": [
            {"name": Employee.Type(t).label, "people": n}
            for t, n in here.order_by().values_list("type").annotate(n=Count("pk")).order_by("-n")
        ],
        "departments": [
            {"name": name or "No department", "people": n}
            for name, n in here.order_by()
            .values_list("department__name")
            .annotate(n=Count("pk"))
            .order_by("-n", "department__name")[:10]
        ],
    }
    if can("payroll.view"):
        slips = Payslip.objects.filter(payroll__status__in=CLOSED, payroll__month__range=within)
        cost = dict(
            slips.order_by()
            .values_list("payroll__month")
            .annotate(v=Sum(F("gross") + F("pf_employer") + F("edli") + F("esi_employer")))
        )
        data["cost"] = [{"month": m, "amount": cost.get(m, Decimal(0))} for m in months]
    if can("staff_attendance.manage") or can("staff_leave.view"):
        marks = Attendance.objects.filter(day__range=within)
        s = Attendance.Status
        good = Count("pk", filter=Q(status=s.PRESENT)) + 0.5 * Count(
            "pk", filter=Q(status=s.HALF_DAY)
        )
        seen = _by_month(marks, "day", Count("pk"))
        came = _by_month(marks, "day", good)
        late = _by_month(marks.filter(late__gt=0), "day", Count("pk"))
        data["attendance"] = [
            {
                "month": m,
                "percent": round(100 * came[m] / seen[m], 1) if seen.get(m) else None,
                "late": late.get(m, 0),
            }
            for m in months
        ]
    if can("staff_leave.view"):
        leave = LeaveRequest.objects.filter(
            status=LeaveRequest.Status.APPROVED, first__range=(now - timedelta(days=365), now)
        )
        data["leave"] = [
            {"name": name, "days": float(n)}
            for name, n in leave.order_by()
            .values_list("type__name")
            .annotate(n=Sum("days"))
            .order_by("-n")
        ]
    if can("recruitment.manage"):
        from talent.models import Candidate, Vacancy

        found = dict(Candidate.objects.order_by().values_list("stage").annotate(n=Count("pk")))
        data["hiring"] = {
            "open_vacancies": Vacancy.objects.filter(is_open=True).count(),
            "stages": [{"name": s.label, "people": found.get(s, 0)} for s in Candidate.Stage],
        }
    return data
