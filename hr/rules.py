"""What several parts of HR share."""

from datetime import date
from zoneinfo import ZoneInfo

from django.utils import timezone

from common.dates import add_months
from common.exceptions import BusinessError
from hr.models import Employee, HrSettings, Payroll, Payslip
from notifications.models import Notification
from notifications.services import tell
from rbac.models import Membership

CLOSED = ("approved", "paid")


def today(academy) -> date:
    return timezone.localtime(timezone.now(), ZoneInfo(academy.timezone)).date()


def settings_of(academy) -> HrSettings:
    return HrSettings.objects.get(academy=academy)


def who_can(codename: str):
    """Active people of this academy who hold a permission."""
    return Membership.objects.filter(
        status=Membership.Status.ACTIVE,
        user__is_active=True,
        role__permissions__codename=codename,
    ).select_related("user")


def not_own(employee: Employee, actor: Membership, codename: str) -> None:
    """Nobody decides about their own money or leave, unless there is nobody else who could."""
    if employee.membership_id == actor.pk and who_can(codename).exclude(pk=actor.pk).exists():
        raise BusinessError("You cannot do this for yourself. Ask someone else who may.")


def hold(employee: Employee) -> Employee:
    """Lock someone's record, so two changes at once cannot both pass the same check."""
    return Employee.objects.select_for_update().get(pk=employee.pk)


def closed_slips(employee: Employee):
    """Payslips that are approved or paid, which later changes must not contradict."""
    return Payslip.objects.filter(employee=employee, payroll__status__in=CLOSED)


def tell_employee(employee: Employee, **message) -> None:
    member = employee.membership
    if member and member.status == Membership.Status.ACTIVE:
        tell([member], academy_id=employee.academy_id, kind=Notification.Kind.HR, **message)


def tell_hr(academy, codename: str, **message) -> None:
    """In the app only, to everyone who holds a permission."""
    tell(
        who_can(codename), academy_id=academy.pk, kind=Notification.Kind.HR, email=False, **message
    )


def open_month(employee: Employee, month: date) -> date:
    """This month, or the next one whose pay is not fixed yet."""
    month = month.replace(day=1)
    last = (
        Payroll.objects.filter(month__gte=month, status__in=CLOSED)
        .order_by("-month")
        .values_list("month", flat=True)
        .first()
    )
    found = add_months(last, 1) if last else month
    if employee.left_on and found > employee.left_on:
        raise BusinessError("Their last salary is fixed. Put this in the final settlement.")
    return found
