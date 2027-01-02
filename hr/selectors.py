"""Reading HR. What a person may see is decided by the view's permission; `mine` is for the
pages where everyone sees only their own."""

from datetime import date, timedelta

from django.db.models import (
    Count,
    Exists,
    F,
    IntegerField,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Sum,
)
from django.db.models.functions import Coalesce

from hr.models import (
    Attendance,
    Employee,
    EmployeeDocument,
    EmployeeTask,
    ExpenseClaim,
    LeaveRequest,
    Letter,
    Loan,
    Payroll,
    Payslip,
    PayslipLine,
    Salary,
    Settlement,
    StaffRequest,
)
from hr.payroll import employed_in
from hr.rules import CLOSED, today
from talent.models import Feedback

SOON = timedelta(days=30)


def employees() -> QuerySet[Employee]:
    """With the name, email and phone of those who sign in taken from their account."""
    user = "membership__user__"
    return (
        Employee.objects.select_related(
            "membership__user",
            "membership__role",
            "department",
            "manager__membership__user",
            "shift",
        )
        .annotate(
            shown_name=Coalesce(f"{user}full_name", "full_name"),
            shown_email=Coalesce(f"{user}email", "email"),
            shown_phone=Coalesce(f"{user}phone", "phone"),
        )
        .order_by("shown_name", "id")
    )


def working(day: date) -> Q:
    return Q(left_on=None) | Q(left_on__gte=day)


def employee_states(academy) -> dict[str, Q]:
    now = today(academy)
    here = working(now)
    return {
        "working": here & Q(joined_on__lte=now),
        "joining": here & Q(joined_on__gt=now),
        "no_salary": here & ~Exists(Salary.objects.filter(employee=OuterRef("pk"))),
        "probation_ending": here & Q(confirmed_on=None, probation_ends_on__lte=now + SOON),
        "contract_ending": here & Q(contract_ends_on__lte=now + SOON),
        "left": ~here,
    }


def own_employee(membership) -> Employee | None:
    return (
        Employee.objects.filter(membership=membership)
        .select_related("academy", "shift", "membership__user", "department")
        .first()
    )


def documents() -> QuerySet[EmployeeDocument]:
    return EmployeeDocument.objects.select_related(
        "employee__membership__user", "academy", "added_by"
    )


def document_states(academy) -> dict[str, Q]:
    now = today(academy)
    return {
        "expiring": Q(expires_on__gte=now, expires_on__lte=now + SOON),
        "expired": Q(expires_on__lt=now),
    }


def leave_requests() -> QuerySet[LeaveRequest]:
    return LeaveRequest.objects.select_related("employee__membership__user", "type", "decided_by")


def leave_states(academy) -> dict[str, Q]:
    now = today(academy)
    approved = Q(status=LeaveRequest.Status.APPROVED)
    return {
        "waiting": Q(status=LeaveRequest.Status.REQUESTED),
        "today": approved & Q(first__lte=now, last__gte=now),
        "upcoming": approved & Q(first__gt=now),
        "declined": Q(status=LeaveRequest.Status.DECLINED),
    }


def claims() -> QuerySet[ExpenseClaim]:
    return ExpenseClaim.objects.select_related(
        "employee__membership__user", "category", "decided_by", "payslip__payroll"
    ).prefetch_related("receipts__academy")


def claim_states() -> dict[str, Q]:
    s = ExpenseClaim.Status
    return {
        "waiting": Q(status=s.REQUESTED),
        "to_pay": Q(status=s.APPROVED),
        "paid": Q(status=s.PAID),
        "declined": Q(status=s.DECLINED),
    }


def attendance_on(academy, day: date) -> QuerySet[Employee]:
    """Everyone who worked here on that day, with what was marked and any leave."""
    row = Attendance.objects.filter(employee=OuterRef("pk"), day=day)
    seen = ("in_at", "out_at", "late", "early", "in_place", "out_place")
    leave = LeaveRequest.objects.filter(
        employee=OuterRef("pk"), status=LeaveRequest.Status.APPROVED, first__lte=day, last__gte=day
    )
    return (
        employees()
        .filter(working(day), joined_on__lte=day)
        .annotate(
            marked=Subquery(row.values("status")[:1]),
            **{name: Subquery(row.values(name)[:1]) for name in seen},
            on_leave=Subquery(leave.values("type__name")[:1]),
            on_half_leave=Subquery(leave.values("half_day")[:1]),
        )
    )


def payrolls() -> QuerySet[Payroll]:
    slips = Payslip.objects.filter(payroll=OuterRef("pk")).order_by().values("payroll")
    return Payroll.objects.select_related("approved_by").annotate(
        people=Coalesce(
            Subquery(slips.annotate(n=Count("pk")).values("n"), output_field=IntegerField()), 0
        ),
        net=Subquery(slips.annotate(n=Sum("net")).values("n")),
    )


def without_salary(payroll: Payroll) -> int:
    """People who worked that month but are not in its payroll."""
    return (
        employed_in(payroll.month)
        .exclude(pk__in=payroll.payslips.order_by().values("employee"))
        .count()
    )


def payslips() -> QuerySet[Payslip]:
    return Payslip.objects.select_related("payroll", "employee")


def payslip_states() -> dict[str, Q]:
    return {
        "pf": Q(pf_employee__gt=0),
        "esi": Q(esi_employer__gt=0),
        "check": ~Q(warnings=[]),
        "unpaid": Q(unpaid_days__gt=0),
    }


def given_out(employee: Employee) -> QuerySet[Payslip]:
    """The payslips someone may see of themselves."""
    return (
        payslips().filter(employee=employee, payroll__status__in=CLOSED).order_by("-payroll__month")
    )


def year_to_date(slip: Payslip, first: date) -> dict:
    """What was earned and taken since the financial year began, up to this payslip."""
    rows = Payslip.objects.filter(
        employee=slip.employee_id,
        payroll__month__range=(first, slip.payroll.month),
    ).filter(Q(payroll__status__in=CLOSED) | Q(pk=slip.pk))
    tds = PayslipLine.objects.filter(payslip__in=rows.values("pk"), goes_to="tds")
    return {
        **rows.order_by().aggregate(
            gross=Sum("gross"), pf=Sum("pf_employee"), net_pay=Sum(F("net") - F("reimbursed"))
        ),
        "tds": tds.aggregate(v=Sum("amount"))["v"] or 0,
    }


def requests(can=None) -> QuerySet[StaffRequest]:
    """Someone who may not see loans does not see who asks for one either."""
    rows = StaffRequest.objects.select_related("employee__membership__user", "decided_by")
    return rows if can is None or can("loan.view") else rows.exclude(kind="loan")


def request_states() -> dict[str, Q]:
    return {
        "waiting": Q(status=StaffRequest.Status.REQUESTED),
        "approved": Q(status=StaffRequest.Status.APPROVED),
        "declined": Q(status=StaffRequest.Status.DECLINED),
    }


def loans() -> QuerySet[Loan]:
    return Loan.objects.select_related("employee__membership__user")


def loan_states() -> dict[str, Q]:
    return {
        "to_give": Q(paid_on=None),
        "open": Q(paid_on__isnull=False, repaid__lt=F("amount")),
        "closed": Q(repaid=F("amount")),
    }


def leavers() -> QuerySet[Employee]:
    todo = EmployeeTask.objects.filter(employee=OuterRef("pk"), when="leaving", done_at=None)
    count = todo.order_by().values("employee").annotate(n=Count("pk")).values("n")
    return (
        employees()
        .filter(left_on__isnull=False)
        .select_related("membership__user", "settlement")
        .annotate(tasks_left=Coalesce(Subquery(count, output_field=IntegerField()), 0))
        .order_by("-left_on", "-id")
    )


def leaver_states() -> dict[str, Q]:
    paid = Exists(Settlement.objects.filter(employee=OuterRef("pk"), paid_on__isnull=False))
    return {"open": ~paid, "settled": Q(paid)}


def letters() -> QuerySet[Letter]:
    return Letter.objects.select_related("employee__membership__user", "by_user")


def celebrations(academy, days: int = 7) -> list[dict]:
    """Birthdays and work anniversaries of the coming days, without the year of birth."""
    now = today(academy)
    ahead = [now + timedelta(days=n) for n in range(days)]
    when = {(d.month, d.day): d for d in ahead}
    birth, work = Q(), Q()
    for month, day in when:
        birth |= Q(date_of_birth__month=month, date_of_birth__day=day)
        work |= Q(joined_on__month=month, joined_on__day=day)
    here = Employee.objects.filter(working(now), joined_on__lte=now).select_related(
        "membership__user"
    )
    found = [
        {"name": e.name, "day": when[e.date_of_birth.month, e.date_of_birth.day], "years": None}
        for e in here.filter(birth)[:50]
    ]
    for e in here.filter(work, joined_on__lt=now - timedelta(days=300))[:50]:
        day = when[e.joined_on.month, e.joined_on.day]
        found.append({"name": e.name, "day": day, "years": day.year - e.joined_on.year})
    return sorted(found, key=lambda x: (x["day"], x["name"]))


def dashboard(academy, can) -> dict:
    """The first screen: a part the reader may not see is left out. `can` checks a permission."""
    now = today(academy)
    data: dict = {"numbers": {}}
    numbers = data["numbers"]
    if can("staff.view"):
        states = employee_states(academy)
        month = now.replace(day=1)
        numbers |= Employee.objects.aggregate(
            working=Count("pk", filter=states["working"]),
            joined=Count("pk", filter=Q(joined_on__gte=month, joined_on__lte=now)),
            probation_ending=Count("pk", filter=states["probation_ending"]),
            contract_ending=Count("pk", filter=states["contract_ending"]),
        )
        data["departments"] = [
            {"id": str(pk) if pk else None, "name": name or "No department", "people": n}
            for pk, name, n in Employee.objects.filter(states["working"])
            .order_by()
            .values_list("department__public_id", "department__name")
            .annotate(n=Count("pk"))
            .order_by("-n", "department__name")[:10]
        ]
    if can("salary.view"):
        states = employee_states(academy)
        numbers["no_salary"] = Employee.objects.filter(states["no_salary"]).count()
    if can("staff_leave.view"):
        states = leave_states(academy)
        numbers |= LeaveRequest.objects.order_by().aggregate(
            leave_waiting=Count("pk", filter=states["waiting"]),
            on_leave=Count("pk", filter=states["today"]),
        )
    if can("expense.view"):
        states = claim_states()
        numbers |= ExpenseClaim.objects.order_by().aggregate(
            claims_waiting=Count("pk", filter=states["waiting"]),
            claims_to_pay=Count("pk", filter=states["to_pay"]),
        )
    if can("employee.view_private"):
        states = document_states(academy)
        numbers["documents_ending"] = EmployeeDocument.objects.filter(
            states["expiring"] | states["expired"]
        ).count()
    if can("hr_request.view"):
        numbers["requests_waiting"] = requests(can).filter(status="requested").count()
    if can("loan.view"):
        numbers["loans_to_give"] = Loan.objects.filter(paid_on=None).count()
    if can("staff.update"):
        numbers["tasks_open"] = EmployeeTask.objects.filter(done_at=None).count()
    if can("feedback.view"):
        numbers["feedback_open"] = Feedback.objects.filter(closed_at=None).count()
    if can("payroll.view"):
        last = payrolls().first()
        data["payroll"] = last and {
            "id": str(last.public_id), "month": last.month, "status": last.status,
            "people": last.people, "net": last.net,
        }  # fmt: skip
    return data
