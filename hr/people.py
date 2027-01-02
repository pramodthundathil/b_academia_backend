"""Employees: adding, changing, private details, documents, salary, and leaving."""

from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from common import audit
from common.exceptions import BusinessError
from courses import files
from hr import loans
from hr.models import (
    Employee,
    EmployeeDocument,
    EmployeeTask,
    HrSettings,
    JobChange,
    PayComponent,
    Salary,
    SalaryLine,
    Settlement,
    TaskTemplate,
)
from hr.pay import month_end
from hr.rules import closed_slips, hold, not_own, tell_employee, today
from ledger import payouts
from rbac import members
from rbac.models import Membership, Role

PUBLIC = [
    "code", "department", "job_title", "type", "manager", "shift", "joined_on",
    "probation_ends_on", "contract_ends_on",
]  # fmt: skip
PRIVATE = [
    "date_of_birth", "gender", "address", "emergency_name", "emergency_phone", "pan",
    "aadhaar_last4", "bank_name", "bank_account", "bank_ifsc", "pf_member", "pf_on_full_wage",
    "eps_member", "uan", "esi_member", "esi_number",
]  # fmt: skip
MOST_DOCUMENTS = 50
# Changes of these are kept as the person's history.
HISTORY = {
    "department": "Department", "job_title": "Job title", "type": "Employment",
    "manager": "Reports to",
}  # fmt: skip


def _say(employee: Employee, field: str) -> str:
    if field == "type":
        return employee.get_type_display()
    found = getattr(employee, field)
    return found.name if hasattr(found, "name") else str(found or "")


# Someone who joined this many days ago still gets the list of what to do for a new employee.
NEW_FOR = 60


def give_tasks(employee: Employee, when: str) -> None:
    """The academy's list of what to do when someone joins or leaves."""
    EmployeeTask.objects.bulk_create(
        EmployeeTask(academy=employee.academy, employee=employee, when=when, name=t.name)
        for t in TaskTemplate.objects.filter(when=when)
    )


@transaction.atomic
def tick(task: EmployeeTask, *, actor: Membership, done: bool) -> EmployeeTask:
    task.done_at, task.done_by = (timezone.now(), actor.user) if done else (None, None)
    task.save()
    return task


@transaction.atomic
def confirm(employee: Employee, *, actor: Membership, day: date) -> Employee:
    """The probation is over, and they stay."""
    employee = hold(employee)
    not_own(employee, actor, "staff.update")
    if employee.confirmed_on:
        raise BusinessError("They are confirmed already.")
    if day < employee.joined_on or employee.left_on:
        raise BusinessError("Choose a day while they work here.")
    old = _say(employee, "type")
    employee.confirmed_on = day
    if employee.type == Employee.Type.PROBATION:
        employee.type = Employee.Type.PERMANENT
    employee.save()
    JobChange.objects.create(
        academy=employee.academy, employee=employee, day=day, what="Confirmed", old=old,
        new=_say(employee, "type"), by_user=actor.user,
    )  # fmt: skip
    audit.record(
        "employee.confirmed", employee, actor=actor.user, academy=employee.academy,
        after={"day": day},
    )  # fmt: skip
    tell_employee(
        employee, title="You are confirmed",
        body=f"Your probation is over. You are confirmed from {day:%-d %b %Y}.", link="/my-hr",
    )  # fmt: skip
    return employee


def _next_code(academy) -> str:
    rules = HrSettings.objects.select_for_update().get(academy=academy)
    while True:
        code = f"EMP{rules.next_code:03}"
        rules.next_code += 1
        if not Employee.objects.filter(code=code).exists():
            rules.save(update_fields=["next_code", "updated_at"])
            return code


def employ(membership: Membership, *, employee: Employee | None = None) -> Employee:
    """Everyone who works here and signs in has an HR record. Called when they are added."""
    if employee is None:
        return Employee.objects.create(
            academy=membership.academy,
            membership=membership,
            full_name=membership.user.full_name,
            code=_next_code(membership.academy),
            joined_on=today(membership.academy),
        )
    employee.membership = membership
    employee.save(update_fields=["membership", "updated_at"])
    return employee


def _check(employee: Employee) -> None:
    if employee.contract_ends_on and employee.contract_ends_on < employee.joined_on:
        raise BusinessError("The contract cannot end before they join.")
    if employee.left_on and employee.left_on < employee.joined_on:
        raise BusinessError("They cannot leave before they join.")
    boss, seen = employee.manager, set()
    while boss:
        if boss.pk == employee.pk or boss.pk in seen:
            raise BusinessError("Someone cannot be their own manager, directly or through others.")
        seen.add(boss.pk)
        boss = boss.manager


@transaction.atomic
def add_employee(
    academy, *, actor: Membership, role: Role | None = None, full_name, email="", phone="", **data
) -> Employee:
    """With a role they can also sign in, and are sent an invite."""
    email, phone = email or "", phone or ""
    data["code"] = data.get("code") or _next_code(academy)
    if Employee.objects.filter(code=data["code"]).exists():
        raise BusinessError("Another employee has this number.")
    employee = Employee(academy=academy, full_name=full_name, email=email, phone=phone, **data)
    _check(employee)
    employee.save()
    audit.record(
        "employee.added", employee, actor=actor.user, academy=academy,
        after=audit.snapshot(employee, PUBLIC),
    )  # fmt: skip
    # Not for those who have worked here for long and are only now written down.
    if employee.joined_on >= today(academy) - timedelta(days=NEW_FOR):
        give_tasks(employee, "joining")
    if role:
        give_access(employee, actor=actor, role=role, email=email)
    return employee


@transaction.atomic
def give_access(employee: Employee, *, actor: Membership, role: Role, email: str) -> Employee:
    """Let an employee sign in."""
    employee = hold(employee)
    if employee.membership_id:
        raise BusinessError("They can sign in already.")
    if not email:
        raise BusinessError("An email address is needed to sign in.")
    kind = "trainer" if role.base_type == Role.BaseType.TRAINER else "staff"
    person = {"full_name": employee.full_name, "email": email, "phone": employee.phone}
    members.add_people(
        employee.academy, actor=actor, kind=kind, people=[person], role=role, employee=employee
    )
    employee.refresh_from_db()
    return employee


@transaction.atomic
def update_employee(employee: Employee, *, actor: Membership, **data) -> Employee:
    employee = hold(employee)
    person = {k: data.pop(k) for k in ("full_name", "email", "phone") if k in data}
    if person and employee.membership_id:
        member = Membership.objects.select_related("user", "role").get(pk=employee.membership_id)
        now = {"full_name": member.user.full_name, "phone": member.user.phone}
        new = {
            "full_name": person.get("full_name", now["full_name"]),
            "phone": person.get("phone", now["phone"]) or None,
        }
        if new != now:
            members.update_person(member, actor=actor, **new)
    else:
        for key, value in person.items():
            setattr(employee, key, value or "")
    fields = [*PUBLIC, *(() if employee.membership_id else ("full_name", "email", "phone"))]
    old = Employee.objects.get(pk=employee.pk)
    before = audit.snapshot(old, fields)
    since = {f: _say(old, f) for f in HISTORY}
    if "joined_on" in data and data["joined_on"] != employee.joined_on:
        if closed_slips(employee).exists():
            raise BusinessError("They have been paid already, so the joining date is fixed.")
    for key, value in data.items():
        setattr(employee, key, value)
    _check(employee)
    employee.save()
    JobChange.objects.bulk_create(
        JobChange(
            academy=employee.academy, employee=employee, day=today(employee.academy), what=what,
            old=since[f], new=_say(employee, f), by_user=actor.user,
        )
        for f, what in HISTORY.items()
        if since[f] != _say(employee, f)
    )  # fmt: skip
    audit.record_update(
        "employee.updated", employee, before, actor=actor.user, academy=employee.academy
    )
    return employee


@transaction.atomic
def update_private(
    employee: Employee, *, actor: Membership, is_approved: bool = False, **data
) -> Employee:
    """Bank account, identity, PF and ESI. The log says what changed, but not the numbers."""
    employee = hold(employee)
    if not is_approved:
        not_own(employee, actor, "employee.manage_private")
    changed = [k for k, v in data.items() if getattr(employee, k) != v]
    for key in changed:
        setattr(employee, key, data[key])
    if changed:
        employee.save()
        audit.record(
            "employee.private_updated",
            employee,
            actor=actor.user,
            academy=employee.academy,
            after={"changed": sorted(changed)},
        )
    return employee


# --- documents ----------------------------------------------------------------------
@transaction.atomic
def add_document(employee: Employee, *, actor: Membership, file, **data) -> EmployeeDocument:
    document = files.attach(
        EmployeeDocument, file, owner={"employee": employee}, most=MOST_DOCUMENTS,
        added_by=actor.user, **data,
    )  # fmt: skip
    audit.record(
        "employee.document_added", document, actor=actor.user, academy=employee.academy,
        after={"employee": str(employee), "kind": document.get_kind_display()},
    )  # fmt: skip
    return document


@transaction.atomic
def remove_document(document: EmployeeDocument, *, actor: Membership) -> None:
    audit.record(
        "employee.document_removed", document, actor=actor.user, academy=document.academy,
        before={"employee": str(document.employee), "kind": document.get_kind_display()},
    )  # fmt: skip
    path = files.path_of(document)
    document.delete()
    transaction.on_commit(lambda: path.unlink(missing_ok=True))


# --- salary -------------------------------------------------------------------------
@transaction.atomic
def set_salary(
    employee: Employee, *, actor: Membership, starts_on: date, lines: list[dict], note: str = "",
    counts_from: date | None = None,
) -> Salary:  # fmt: skip
    """The salary from a month on. Saving the same month again replaces it. With an earlier
    `counts_from`, what the paid months fell short of it is added to the first salary."""
    employee = hold(employee)
    not_own(employee, actor, "salary.manage")
    starts_on = starts_on.replace(day=1)
    if employee.left_on and starts_on > employee.left_on:
        raise BusinessError("They will have left by then.")
    if closed_slips(employee).filter(payroll__month__gte=starts_on).exists():
        raise BusinessError("The payroll of that month is approved. Start from a later month.")
    amounts: dict[PayComponent, Decimal] = {}
    for line in lines:
        if line["component"] in amounts:
            raise BusinessError(f"{line['component'].name} is there twice.")
        amounts[line["component"]] = line["amount"]
    if not any(c.kind == PayComponent.Kind.EARNING and a for c, a in amounts.items()):
        raise BusinessError("Enter at least one earning.")
    if counts_from and counts_from < starts_on:
        gross = sum((a for c, a in amounts.items() if c.kind == "earning"), Decimal(0))
        since = counts_from.replace(day=1)
        owed = loans.arrears(employee, new_gross=gross, since=since, until=starts_on)
        if owed <= 0:
            raise BusinessError("There are no paid months since then that this would add to.")
        loans.add_extra(
            employee, actor=actor, month=starts_on, kind="earning", amount=owed,
            name=f"Arrears from {since:%b %Y}",
        )  # fmt: skip
    Salary.objects.filter(employee=employee, starts_on=starts_on).delete()
    salary = Salary.objects.create(
        academy=employee.academy, employee=employee, starts_on=starts_on, note=note,
        by_user=actor.user,
    )  # fmt: skip
    SalaryLine.objects.bulk_create(
        SalaryLine(academy=employee.academy, salary=salary, component=c, amount=a)
        for c, a in amounts.items()
        if a
    )
    # The log can be read with fewer permissions than salaries need, so it has no amounts.
    audit.record(
        "employee.salary_set", employee, actor=actor.user, academy=employee.academy,
        after={"from": starts_on},
    )  # fmt: skip
    return salary


# --- leaving --------------------------------------------------------------------------
@transaction.atomic
def record_exit(
    employee: Employee, *, actor: Membership, left_on: date, exit_reason: str, exit_note: str = "",
    suspend: bool = False, is_approved: bool = False,
) -> Employee:  # fmt: skip
    employee = hold(employee)
    if not is_approved:
        not_own(employee, actor, "staff.suspend")
    if employee.left_on:
        raise BusinessError("Their last day is set already.")
    last = closed_slips(employee).order_by("-payroll__month").select_related("payroll").first()
    if last and month_end(last.payroll.month) > left_on:
        raise BusinessError(
            f"They were paid for the whole of {last.payroll.month:%B %Y}. Reopen that payroll "
            "first, or choose its last day."
        )
    employee.left_on, employee.exit_reason, employee.exit_note = left_on, exit_reason, exit_note
    _check(employee)
    employee.save()
    audit.record(
        "employee.exit_recorded", employee, actor=actor.user, academy=employee.academy,
        after=audit.snapshot(employee, ["left_on", "exit_reason"]),
    )  # fmt: skip
    give_tasks(employee, "leaving")
    if suspend and employee.membership_id:
        if left_on > today(employee.academy):
            raise BusinessError(
                "Their last day is still to come, so keep their sign-in until then."
            )
        member = Membership.objects.select_related("user", "role", "academy").get(
            pk=employee.membership_id
        )
        if member.status == Membership.Status.ACTIVE:
            members.set_status(member, actor=actor, active=False)
    return employee


@transaction.atomic
def undo_exit(employee: Employee, *, actor: Membership) -> Employee:
    employee = hold(employee)
    not_own(employee, actor, "staff.suspend")
    if not employee.left_on:
        raise BusinessError("They have not left.")
    if hasattr(employee, "gratuity"):
        raise BusinessError("Their gratuity is paid. Add them as a new employee instead.")
    settlement = Settlement.objects.filter(employee=employee).first()
    if settlement and settlement.paid_on:
        raise BusinessError("Their final settlement is paid. Add them as a new employee instead.")
    for kind in ("settlement", "gratuity"):
        payouts.check_free(kind, employee.public_id)
    if settlement:
        settlement.delete()
    employee.tasks.filter(when="leaving").delete()
    before = audit.snapshot(employee, ["left_on", "exit_reason"])
    employee.left_on, employee.exit_reason, employee.exit_note = None, "", ""
    employee.save()
    audit.record_update(
        "employee.exit_undone", employee, before, actor=actor.user, academy=employee.academy
    )
    return employee
