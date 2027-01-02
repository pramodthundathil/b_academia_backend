"""How each person is doing with leads and calls between two days.

A call counts for whoever logged it. A lead that joined or was lost counts for whoever has it.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db.models import (
    Case,
    Count,
    F,
    FloatField,
    IntegerField,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Sum,
    When,
    Window,
)
from django.db.models import Value as V
from django.db.models.functions import Coalesce, Rank, TruncDay, TruncMonth, TruncWeek
from django.utils import timezone

from crm.models import Activity, CallStatus, FollowUp, Lead, Stage
from crm.selectors import by_stage
from rbac.models import Membership, Role

USUAL_DAYS = 30
MOST_DAYS = 366
WON, LOST = Q(stage__kind=Stage.Kind.WON), Q(stage__kind=Stage.Kind.LOST)
CONNECTED = Q(call_status=CallStatus.CONNECTED)
# What people can be ranked by, each with what puts those who are equal in order.
RANKS = {
    "joined": ["joined", "connected", "calls"],
    "conversion": ["conversion", "joined", "connected"],
    "calls": ["calls", "connected", "joined"],
    "connected": ["connected", "calls", "joined"],
    "follow_ups": ["follow_ups", "calls", "joined"],
}


@dataclass(frozen=True)
class Period:
    """Whole days where the academy is, the last one included."""

    first: date
    last: date
    zone: ZoneInfo

    def within(self, field: str) -> Q:
        start = datetime.combine(self.first, time.min, self.zone)
        end = datetime.combine(self.last + timedelta(days=1), time.min, self.zone)
        return Q(**{f"{field}__gte": start, f"{field}__lt": end})


def period(academy, first: date | None = None, last: date | None = None) -> Period:
    """The last 30 days unless asked otherwise. Nothing has happened after today."""
    zone = ZoneInfo(academy.timezone)
    today = timezone.localtime(timezone.now(), zone).date()
    last = min(last or today, today)
    return Period(first or last - timedelta(days=USUAL_DAYS - 1), last, zone)


def _calls(when: Period) -> QuerySet[Activity]:
    return Activity.objects.filter(when.within("created_at"), kind=Activity.Kind.CALL)


def _closed(when: Period) -> QuerySet[Lead]:
    return Lead.objects.filter(when.within("closed_at"))


def _finished(when: Period) -> QuerySet[FollowUp]:
    return FollowUp.objects.filter(when.within("ended_in__created_at"), status=FollowUp.Status.DONE)


# --- everyone, side by side --------------------------------------------------------------
def _number(rows: QuerySet, whose: str, outer: str) -> Coalesce:
    """How many of these rows are of the person in the outer query."""
    mine = rows.filter(**{whose: OuterRef(outer)}).order_by().values(whose)
    return Coalesce(Subquery(mine.annotate(n=Count("pk")).values("n")), 0)


def _people(when: Period) -> QuerySet[Membership]:
    """Everyone who works with leads, and anyone who no longer does but did something then."""
    calls, closed = _calls(when), _closed(when)
    # Counted once for everyone: looking them up for each person reads the whole table each time.
    finished = (
        _finished(when)
        .filter(ended_in__by_user__isnull=False)
        .order_by()
        .values_list("ended_in__by_user")
        .annotate(Count("pk"))
    )
    works = Q(
        status=Membership.Status.ACTIVE,
        user__is_active=True,
        role__in=Role.objects.filter(permissions__codename="lead.view"),
    )
    did = Q(calls__gt=0) | Q(joined__gt=0) | Q(lost__gt=0) | Q(follow_ups__gt=0)
    return (
        Membership.objects.select_related("user", "role")
        .annotate(
            calls=_number(calls, "by_user", "user"),
            connected=_number(calls.filter(CONNECTED), "by_user", "user"),
            follow_ups=Case(
                *[When(user=user, then=V(n)) for user, n in finished],
                default=V(0),
                output_field=IntegerField(),
            ),
            joined=_number(closed.filter(WON), "assigned_to", "pk"),
            lost=_number(closed.filter(LOST), "assigned_to", "pk"),
        )
        .annotate(
            conversion=Case(
                When(
                    Q(joined__gt=0) | Q(lost__gt=0),
                    then=F("joined") * V(100.0) / (F("joined") + F("lost")),
                ),
                output_field=FloatField(),
            )
        )
        .filter(works | did)
    )


def leaderboard(when: Period, by: str = "joined") -> QuerySet[Membership]:
    order = RANKS.get(by, RANKS["joined"])
    return (
        _people(when)
        .annotate(rank=Window(Rank(), order_by=F(order[0]).desc(nulls_last=True)))
        .order_by(*[F(name).desc(nulls_last=True) for name in order], "user__full_name", "id")
    )


def ranks(when: Period, member: Membership) -> dict:
    """Where this person stands in each ranking, and out of how many. Nothing about the others.
    There is no place for nothing done."""
    numbers = {row["pk"]: row for row in _people(when).order_by().values("pk", *RANKS)}
    mine = numbers.get(member.pk, {})

    def place(name: str) -> int | None:
        if not mine.get(name):
            return None
        return 1 + sum((row[name] or 0) > mine[name] for row in numbers.values())

    return {"people": len(numbers), "ranks": {name: place(name) for name in RANKS}}


# --- one person, or everyone together -----------------------------------------------------
def percent(part: int, whole: int) -> int | None:
    return round(part * 100 / whole) if whole else None


def _steps(when: Period) -> tuple[str, type, list[date]]:
    """Days, weeks or months, so that a chart never has too many bars. And when each starts."""
    days = (when.last - when.first).days + 1
    if days <= 31:
        return "day", TruncDay, [when.first + timedelta(days=n) for n in range(days)]
    if days <= 182:
        monday = when.first - timedelta(days=when.first.weekday())
        weeks = (when.last - monday).days // 7 + 1
        return "week", TruncWeek, [monday + timedelta(weeks=n) for n in range(weeks)]
    first, last = (d.year * 12 + d.month - 1 for d in (when.first, when.last))
    return "month", TruncMonth, [date(n // 12, n % 12 + 1, 1) for n in range(first, last + 1)]


def report(when: Period, member: Membership | None = None) -> dict:
    """A fixed number of queries, however much was done."""
    calls, closed, finished = _calls(when), _closed(when), _finished(when)
    added = Lead.objects.filter(when.within("created_at"))
    if member:
        calls = calls.filter(by_user=member.user_id)
        finished = finished.filter(ended_in__by_user=member.user_id)
        closed, added = closed.filter(assigned_to=member), added.filter(assigned_to=member)

    by_status = dict(calls.order_by().values_list("call_status").annotate(Count("pk")))
    total, connected = sum(by_status.values()), by_status.get(CallStatus.CONNECTED, 0)
    ended = closed.order_by().aggregate(
        joined=Count("pk", filter=WON),
        lost=Count("pk", filter=LOST),
        joined_with_nobody=Count("pk", filter=WON & Q(assigned_to=None)),
    )
    unit, trunc, starts = _steps(when)

    def per_step(rows, field, **counts) -> dict[date, dict]:
        found = rows.order_by().annotate(step=trunc(field, tzinfo=when.zone)).values("step")
        return {r["step"].date(): r for r in found.annotate(**counts)}

    called = per_step(
        calls, "created_at", calls=Count("pk"), connected=Count("pk", filter=CONNECTED)
    )
    won = per_step(closed.filter(WON), "closed_at", joined=Count("pk"))
    return {
        "from": when.first,
        "to": when.last,
        "numbers": {
            "calls": total,
            "connected": connected,
            "connected_percent": percent(connected, total),
            "minutes": calls.aggregate(n=Sum("duration_minutes"))["n"] or 0,
            **finished.aggregate(
                follow_ups=Count("pk"), late=Count("pk", filter=Q(days_late__gt=0))
            ),
            "new_leads": added.count(),
            **ended,
            "conversion": percent(ended["joined"], ended["joined"] + ended["lost"]),
        },
        "call_statuses": [
            {"status": s.value, "name": s.label, "calls": by_status.get(s.value, 0)}
            for s in CallStatus
        ],
        "unit": unit,
        "trend": [
            {
                "start": max(start, when.first),
                "calls": called.get(start, {}).get("calls", 0),
                "connected": called.get(start, {}).get("connected", 0),
                "joined": won.get(start, {}).get("joined", 0),
            }
            for start in starts
        ],
    }


def stages_now(member: Membership) -> list[dict]:
    """The leads this person has today, whatever the period."""
    return by_stage(Lead.objects.filter(assigned_to=member))
