from datetime import timedelta
from decimal import Decimal

from django.db.models import Case, Count, DecimalField, ExpressionWrapper, F, Q, Sum, Value, When
from django.db.models.functions import Greatest
from django.utils import timezone

from assignments.models import SubmissionFile
from certificates.models import CertificateImage
from courses.models import CourseImage, Material, MaterialCover
from exams.models import AnswerFile
from hr.models import EmployeeDocument, ExpenseReceipt
from ledger.models import BillFile, VoucherFile
from rbac.models import Membership
from talent.models import NoticeFile, Resume
from tenants.models import (
    Academy,
    AcademySubscription,
    BillingSettings,
    Discount,
    PlatformInvoice,
    UsageCounter,
)

GB = 1024**3
BILLABLE = [AcademySubscription.Status.ACTIVE, AcademySubscription.Status.PAST_DUE]


def current_usage(academy: Academy) -> dict[str, float]:
    people = (
        Membership.objects.all_tenants()
        .filter(academy=academy)
        .exclude(status=Membership.Status.SUSPENDED)
        .aggregate(
            students=Count("id", filter=Q(role__base_type="student")),
            trainers=Count("id", filter=Q(role__base_type="trainer")),
        )
    )
    # Counted from the files themselves, so it is never out of date.
    stored = sum(
        model.objects.all_tenants().filter(academy=academy).aggregate(v=Sum("size"))["v"] or 0
        for model in (
            Material,
            MaterialCover,
            CourseImage,
            SubmissionFile,
            AnswerFile,
            CertificateImage,
            EmployeeDocument,
            ExpenseReceipt,
            Resume,
            NoticeFile,
            VoucherFile,
            BillFile,
        )
    )
    counter = (
        UsageCounter.objects.all_tenants()
        .filter(academy=academy, period=timezone.now().strftime("%Y-%m"))
        .first()
    )
    return {
        "students": people["students"],
        "trainers": people["trainers"],
        "storage": round(stored / GB, 2),
        "live_hours": round(counter.live_minutes / 60, 1) if counter else 0,
    }


def plan_limits(plan) -> dict[str, int]:
    return {
        "students": plan.max_students,
        "trainers": plan.max_trainers,
        "storage": plan.storage_gb,
        "live_hours": plan.live_hours_month,
    }


USAGE_LABELS = {
    "students": "Students",
    "trainers": "Trainers",
    "storage": "Storage (GB)",
    "live_hours": "Live hours this month",
}


def usage_vs_limits(academy: Academy, plan) -> list[dict]:
    usage, limits = current_usage(academy), plan_limits(plan)
    rows = []
    for key, label in USAGE_LABELS.items():
        percent = round(100 * usage[key] / limits[key]) if limits[key] else 100
        state = "bad" if percent >= 100 else "warn" if percent >= 80 else "ok"
        rows.append(
            {
                "label": label,
                "used": usage[key],
                "limit": limits[key],
                "percent": percent,
                "bar": min(percent, 100),
                "state": state,
            }
        )
    return rows


def academies_with_plan():
    return Academy.objects.select_related(
        "owner", "subscription__plan", "subscription__plan_price", "subscription__discount"
    )


def monthly_recurring_revenue() -> Decimal:
    """Monthly value of running plans, after discounts and without GST."""
    number = DecimalField(max_digits=20, decimal_places=6)
    price = F("plan_price__amount")
    discounted = Case(
        When(Q(discount=None) | Q(discount_left=0), then=price),
        When(
            discount__type=Discount.Type.PERCENT,
            then=price * (Value(Decimal(100)) - F("discount__value")) / Value(Decimal(100)),
        ),
        default=Greatest(price - F("discount__value"), Value(Decimal(0))),
        output_field=number,
    )
    value = AcademySubscription.objects.filter(status__in=BILLABLE).aggregate(
        v=Sum(ExpressionWrapper(discounted / F("plan_price__months"), output_field=number))
    )["v"] or Decimal(0)
    config = BillingSettings.load()
    if config.prices_include_gst:
        value = value * 100 / (100 + config.gst_rate)
    return value.quantize(Decimal("0.01"))


def dashboard_stats(days: int) -> dict:
    now = timezone.now()
    since = now - timedelta(days=days)
    stats = Academy.objects.aggregate(
        active=Count("id", filter=Q(status="active")),
        trial=Count("id", filter=Q(status="trial")),
        suspended=Count("id", filter=Q(status="suspended")),
        signups=Count("id", filter=Q(created_at__gte=since)),
        churned=Count("id", filter=Q(cancelled_at__gte=since)),
    )
    stats["mrr"] = monthly_recurring_revenue()
    stats["students"] = (
        Membership.objects.all_tenants().filter(role__base_type="student", status="active").count()
    )
    paid = PlatformInvoice.objects.aggregate(
        collected=Sum(F("amount") + F("tax"), filter=Q(status="paid", paid_at__gte=since)),
        outstanding=Sum(F("amount") + F("tax"), filter=Q(status="pending")),
    )
    stats["collected"] = paid["collected"] or Decimal("0")
    stats["outstanding"] = paid["outstanding"] or Decimal("0")
    return stats


def trials_ending(days: int = 7, limit: int = 8):
    return (
        AcademySubscription.objects.filter(
            status=AcademySubscription.Status.TRIAL,
            current_period_end=None,  # already paid: nothing to chase
            trial_ends_at__lte=timezone.now() + timedelta(days=days),
        )
        .exclude(academy__status=Academy.Status.CANCELLED)
        .select_related("academy", "plan")
        .order_by("trial_ends_at")[:limit]
    )


def overdue_invoices(limit: int = 8):
    return (
        PlatformInvoice.objects.filter(status="pending", due_at__lt=timezone.now())
        .select_related("academy")
        .order_by("due_at")[:limit]
    )
