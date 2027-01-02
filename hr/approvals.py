"""Who has to agree to a request, one step after another, and telling everyone about it.

Each academy makes its own steps for each kind of request. A request keeps the steps it was sent
with. The module of each kind asks `act` first, and does what approval means only when it is True.
"""

from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from common import audit
from common.exceptions import BusinessError
from hr.models import BOOK_KINDS, Approval, ApprovalStep, ApprovalTask, Employee, RequestKind
from hr.rules import tell_employee, who_can
from notifications.models import Notification
from notifications.services import tell
from rbac.models import Membership
from rbac.selectors import role_permissions

K, T = RequestKind, ApprovalTask.Status
OVERRIDE = "approval.override"
# Without steps of their own: whoever has this permission decides.
DEFAULT = {
    K.LEAVE: "staff_leave.decide",
    K.EXPENSE: "expense.decide",
    K.LOAN: "loan.manage",
    K.ATTENDANCE: "staff_attendance.manage",
    K.OVERTIME: "payroll.run",
    K.PROFILE: "employee.manage_private",
    K.RESIGNATION: "staff.suspend",
    K.OTHER: "hr_request.view",
    K.VOUCHER: "voucher.approve",
    K.BILL: "voucher.approve",
    K.PAY_VENDOR: "payout.approve",
    K.PAY_SALARY: "payout.approve",
    K.PAY_CLAIM: "payout.approve",
    K.PAY_LOAN: "payout.approve",
    K.PAY_EXIT: "payout.approve",
}
INBOX = "/my-hr/approvals"
MINE = {
    K.LEAVE: "/my-hr/leave", K.EXPENSE: "/my-hr/expenses", K.VOUCHER: "/accounts/vouchers",
    K.PAY_SALARY: "/hr/payroll", K.PAY_CLAIM: "/my-hr/expenses", K.PAY_LOAN: "/my-hr/loans",
    K.PAY_EXIT: "/hr/leaving", K.BILL: "/accounts/bills", K.PAY_VENDOR: "/accounts/bills",
}  # fmt: skip


def own_page(kind: str) -> str:
    return MINE.get(kind, "/my-hr/requests")


# --- the steps of an academy ---------------------------
@transaction.atomic
def save_steps(academy, kind: str, steps: list[dict], *, actor: Membership) -> None:
    """Replace the steps of one kind. Requests already sent keep theirs."""
    for step in steps:
        role = step.get("role")
        if role and role.base_type == "student":
            raise BusinessError("Students cannot approve.")
        if step["who"] == "person" and not step["person"].membership_id:
            raise BusinessError(f"{step['person'].name} does not sign in, so cannot approve.")
    before = [_say(s) for s in ApprovalStep.objects.filter(kind=kind)]
    ApprovalStep.objects.filter(kind=kind).delete()
    ApprovalStep.objects.bulk_create(
        ApprovalStep(
            academy=academy, kind=kind, order=n, who=s["who"], above=s.get("above"),
            role=s["role"] if s["who"] == "role" else None,
            person=s["person"] if s["who"] == "person" else None,
        )
        for n, s in enumerate(steps, start=1)
    )  # fmt: skip
    after = [_say(s) for s in ApprovalStep.objects.filter(kind=kind)]
    audit.record(
        "approval.steps_changed", academy, actor=actor.user, academy=academy,
        before={"kind": kind, "steps": before}, after={"kind": kind, "steps": after},
    )  # fmt: skip


def _say(step: ApprovalStep) -> str:
    who = step.role or step.person or step.get_who_display()
    return f"{who}" + (f", above {step.above}" if step.above is not None else "")


def active(members=None):
    rows = Membership.objects if members is None else members
    return rows.filter(status=Membership.Status.ACTIVE, user__is_active=True)


def _resolve(step: ApprovalStep, employee: Employee) -> dict | None:
    """The person or role a step means for this employee. None when there is nobody else."""
    if step.who == "role":
        others = active().filter(role=step.role).exclude(pk=employee.membership_id)
        return {"role": step.role, "label": step.role.name} if others.exists() else None
    found = {
        "manager": employee.manager,
        "head": employee.department.head if employee.department else None,
        "person": step.person,
    }[step.who]
    if not found or not found.membership_id or found.pk == employee.pk:
        return None
    if not active().filter(pk=found.membership_id).exists():
        return None
    return {"member": found.membership, "label": found.name}


def start(
    kind: str, source_id, *, employee: Employee, summary: str, size: Decimal | None = None
) -> Approval:
    """Call once, in the transaction that saves the request."""
    found, seen = [], set()
    for step in ApprovalStep.objects.filter(kind=kind).select_related(
        "role", "person__membership__user"
    ):
        if step.above is not None and (size is None or size <= step.above):
            continue
        who = _resolve(step, employee)
        key = who and (who.get("member") or who.get("role")).pk, who and "role" in who
        # Nobody is asked twice: a manager who is also the head of the department, say.
        if who and key not in seen:
            seen.add(key)
            found.append(who)
    if not found:
        found = [{"permission": DEFAULT[kind], "label": "Accounts" if kind in BOOK_KINDS else "HR"}]
    approval = Approval.objects.create(
        academy_id=employee.academy_id, kind=kind, source_id=source_id, employee=employee,
        summary=summary[:300], size=size,
    )  # fmt: skip
    tasks = [
        ApprovalTask.objects.create(
            academy_id=employee.academy_id, approval=approval, order=n,
            status=T.WAITING if n == 1 else T.LATER, **who,
        )
        for n, who in enumerate(found, start=1)
    ]  # fmt: skip
    _ask(approval, tasks[0])
    tell_employee(
        employee, email=False, title=f"{approval.get_kind_display()}: sent",
        body=f"{summary}\n\nIt is with {tasks[0].label} now.", link=own_page(kind),
    )  # fmt: skip
    return approval


def approvers(task: ApprovalTask, *, besides: int | None = None):
    """The people who can decide this step."""
    if task.permission:
        people = who_can(task.permission)
    elif task.role_id:
        people = active().filter(role=task.role_id)
    else:
        people = active().filter(pk=task.member_id)
    return people.exclude(pk=besides).select_related("user")


def _ask(approval: Approval, task: ApprovalTask, *, again: bool = False) -> None:
    name = approval.employee.name
    tell(
        approvers(task, besides=approval.employee.membership_id),
        academy_id=approval.academy_id, kind=Notification.Kind.HR, button="Decide",
        title=f"{'Still waiting for you' if again else 'To approve'}: {name}",
        body=f"{approval.get_kind_display()}. {approval.summary}", link=INBOX,
    )  # fmt: skip


# --- deciding ---------------------------
def may_act(task: ApprovalTask, approval: Approval, member: Membership) -> bool:
    permissions = role_permissions(member.role)
    is_asked = (
        task.member_id == member.pk
        or (task.role_id is not None and task.role_id == member.role_id)
        or (task.permission and task.permission in permissions)
    )
    return bool(is_asked or OVERRIDE in permissions)


def _check_own(approval: Approval, task: ApprovalTask, actor: Membership) -> None:
    """Nobody decides about themselves, unless nobody else could."""
    if approval.employee.membership_id != actor.pk:
        return
    others = approvers(task, besides=actor.pk).exists()
    if others or who_can(OVERRIDE).exclude(pk=actor.pk).exists():
        raise BusinessError("You cannot do this for yourself. Ask someone else who may.")


def act(
    kind: str, source_id, *, actor: Membership, approve: bool, note: str = "", terms=None
) -> tuple[bool, dict]:
    """Decide the step that waits. True when that was the last one, or when it was declined.
    Also gives back what the steps changed. Must run in a transaction."""
    approval = (
        Approval.objects.select_for_update(of=["self"])
        .select_related("employee__membership__user", "employee__academy")
        .filter(kind=kind, source_id=source_id)
        .first()
    )
    if approval is None:  # entered by HR itself, which needs no other approval
        return True, terms or {}
    task = approval.tasks.filter(status=T.WAITING).first()
    if approval.status != Approval.Status.WAITING or task is None:
        raise BusinessError("This request has been decided already.")
    _check_own(approval, task, actor)
    if not may_act(task, approval, actor):
        raise BusinessError(f"This is waiting for {task.label}.")
    task.status = T.APPROVED if approve else T.DECLINED
    task.by_user, task.acted_at, task.note = actor.user, timezone.now(), note
    task.save()
    approval.terms |= terms or {}
    following = approval.tasks.filter(status=T.LATER).first() if approve else None
    if following:
        following.status = T.WAITING
        following.save()
        approval.reminded_at = None
        approval.save()
        _ask(approval, following)
        tell_employee(
            approval.employee, email=False, link=own_page(kind),
            title=f"{approval.get_kind_display()}: one step further",
            body=f"{approval.summary}\n\n{actor.user.full_name} approved. "
            f"It is with {following.label} now." + (f"\n\n{note}" if note else ""),
        )  # fmt: skip
        audit.record(
            "approval.step_approved", approval, actor=actor.user, academy=approval.academy,
            reason=note, after={"step": task.order},
        )  # fmt: skip
        return False, approval.terms
    approval.status = Approval.Status.APPROVED if approve else Approval.Status.DECLINED
    approval.save()
    approval.tasks.filter(status=T.LATER).update(status=T.CANCELLED)
    _tell_earlier(approval, actor, "approved" if approve else "declined", note)
    return True, approval.terms


def terms_of(source_id) -> dict:
    """What earlier steps changed."""
    found = Approval.objects.filter(source_id=source_id).values_list("terms", flat=True).first()
    return found or {}


def _tell_earlier(approval: Approval, actor: Membership, what: str, note: str) -> None:
    """Those who agreed before also hear how it ended."""
    earlier = active().filter(user__in=approval.tasks.filter(status=T.APPROVED).values("by_user"))
    tell(
        earlier.exclude(pk__in=[actor.pk, approval.employee.membership_id or 0]),
        academy_id=approval.academy_id, kind=Notification.Kind.HR, email=False,
        title=f"{approval.get_kind_display()} {what}: {approval.employee.name}",
        body=approval.summary + (f"\n\n{note}" if note else ""), link=f"{INBOX}?show=decided",
    )  # fmt: skip


def sender_of(kind: str, source_id) -> Employee:
    """Whose request it is."""
    return (
        Approval.objects.select_related("employee__membership__user", "employee__academy")
        .get(kind=kind, source_id=source_id)
        .employee
    )


def drop_old(kind: str, source_id) -> None:
    """A request that was sent back is sent again, with new steps. The audit log keeps the old."""
    Approval.objects.filter(kind=kind, source_id=source_id).exclude(
        status=Approval.Status.WAITING
    ).delete()


def withdraw(kind: str, source_id, *, actor: Membership) -> None:
    """The request was taken back. Whoever it was waiting for is told."""
    approval = (
        Approval.objects.select_for_update(of=["self"])
        .select_related("employee__membership__user")
        .filter(kind=kind, source_id=source_id, status=Approval.Status.WAITING)
        .first()
    )
    if approval is None:
        return
    task = approval.tasks.filter(status=T.WAITING).first()
    approval.status = Approval.Status.CANCELLED
    approval.save()
    approval.tasks.filter(status__in=[T.WAITING, T.LATER]).update(status=T.CANCELLED)
    if task:
        tell(
            approvers(task, besides=actor.pk),
            academy_id=approval.academy_id, kind=Notification.Kind.HR, email=False,
            title=f"Withdrawn: {approval.employee.name}", body=approval.summary, link=INBOX,
        )  # fmt: skip


def remind(academy, days: int) -> int:
    """Ask again about requests that have waited this long, and tell who sent them."""
    now = timezone.now()
    old = now - timedelta(days=days)
    waiting = (
        Approval.objects.filter(status=Approval.Status.WAITING, updated_at__lte=old)
        .filter(Q(reminded_at=None) | Q(reminded_at__lte=old))
        .select_related("employee__membership__user")
        .prefetch_related("tasks")
    )
    done = 0
    for approval in waiting:
        task = next((t for t in approval.tasks.all() if t.status == T.WAITING), None)
        if task is None:
            continue
        # Not save(): the time of the last change says how long it has waited.
        Approval.objects.filter(pk=approval.pk).update(reminded_at=now)
        _ask(approval, task, again=True)
        tell_employee(
            approval.employee, email=False, link=own_page(approval.kind),
            title=f"{approval.get_kind_display()}: still waiting",
            body=f"{approval.summary}\n\nWe reminded {task.label}.",
        )  # fmt: skip
        done += 1
    return done


# --- reading ---------------------------
def waiting_for(member: Membership):
    """The steps this person can decide because they were asked."""
    asked = (
        Q(member=member) | Q(role=member.role_id) | Q(permission__in=role_permissions(member.role))
    )
    return (
        ApprovalTask.objects.filter(asked, status=T.WAITING)
        .exclude(approval__employee__membership=member)
        .select_related("approval__employee__membership__user")
        .prefetch_related("approval__tasks__by_user")
        .order_by("created_at", "id")
    )


def decided_by(member: Membership):
    return (
        ApprovalTask.objects.filter(by_user=member.user)
        .select_related("approval__employee__membership__user")
        .prefetch_related("approval__tasks__by_user")
        .order_by("-acted_at", "-id")
    )


def attach(rows: list) -> list:
    """Put the approval of each request on it, with one query for all."""
    found = {
        a.source_id: a
        for a in Approval.objects.filter(source_id__in=[r.public_id for r in rows])
        .select_related("employee")
        .prefetch_related("tasks__by_user")
    }
    for row in rows:
        row.approval = found.get(row.public_id)
    return rows
