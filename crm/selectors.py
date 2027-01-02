from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Count, Max, OuterRef, Q, QuerySet, Subquery
from django.utils import timezone

from crm.models import Activity, CallStatus, FollowUp, Lead, Source, Stage, WhatsAppMessage
from rbac.models import Membership
from rbac.selectors import role_permissions

OPEN = Q(stage__kind=Stage.Kind.OPEN)


def sees_all(membership) -> bool:
    return "lead.view_all" in role_permissions(membership.role)


def leads_for(membership) -> QuerySet[Lead]:
    """Everyone's leads with `lead.view_all`, otherwise only those given to this person."""
    leads = Lead.objects.all()
    return leads if sees_all(membership) else leads.filter(assigned_to=membership)


def with_names(leads: QuerySet[Lead]) -> QuerySet[Lead]:
    return leads.select_related("stage", "course", "assigned_to__user", "student")


def history(lead: Lead) -> QuerySet[Activity]:
    """What happened with a lead, each with the follow-up it ended and the one it planned."""
    return lead.activities.select_related("by_user", "planned", "ended")


def follow_ups(lead: Lead) -> QuerySet[FollowUp]:
    """The open one first, then the latest."""
    return lead.follow_ups.select_related(
        "planned_in__by_user", "planned_in__ended", "ended_in__by_user"
    )


MOST_PEOPLE = 10


def overview(lead: Lead) -> dict:
    """The numbers of one lead, and who has been in touch with them, the latest first."""
    done = Q(ended__status=FollowUp.Status.DONE)
    touch = Q(kind=Activity.Kind.CALL) | done
    counts = {
        "calls": Count("pk", filter=Q(kind=Activity.Kind.CALL)),
        "connected": Count("pk", filter=Q(call_status=CallStatus.CONNECTED)),
        "follow_ups": Count("pk", filter=done),
        "late": Count("pk", filter=done & Q(ended__days_late__gt=0)),
        "last_at": Max("created_at"),
    }
    touches = lead.activities.filter(touch).order_by()
    people = (
        touches.values("by_user", "by_user__full_name")
        .annotate(**counts)
        .order_by("-last_at", "by_user")[:MOST_PEOPLE]
    )
    return {
        **touches.aggregate(**counts),
        "people": [{**p, "name": p["by_user__full_name"] or ""} for p in people],
        "next": follow_ups(lead).filter(status=FollowUp.Status.PLANNED).first(),
    }


def with_last_message(leads: QuerySet[Lead]) -> QuerySet[Lead]:
    last = WhatsAppMessage.objects.filter(lead=OuterRef("pk")).values("text")[:1]
    return leads.annotate(last_message=Subquery(last))


def calls_for(membership) -> QuerySet[Activity]:
    calls = Activity.objects.filter(kind=Activity.Kind.CALL).select_related("lead", "by_user")
    return calls if sees_all(membership) else calls.filter(lead__assigned_to=membership)


def finished_follow_ups(membership) -> QuerySet[FollowUp]:
    """Those that were done, the latest first."""
    done = (
        FollowUp.objects.filter(status=FollowUp.Status.DONE, ended_in__isnull=False)
        .select_related("lead", "planned_in__by_user", "planned_in__ended", "ended_in__by_user")
        .order_by("-ended_in__created_at", "-id")
    )
    return done if sees_all(membership) else done.filter(lead__assigned_to=membership)


def agents() -> QuerySet[Membership]:
    """Who leads can be given to."""
    return (
        Membership.objects.filter(
            status=Membership.Status.ACTIVE,
            user__is_active=True,
            role__permissions__codename="lead.view",
        )
        .select_related("user", "role")
        .order_by("user__full_name", "id")
    )


def today(academy) -> tuple[datetime, datetime]:
    """When today starts and ends where the academy is."""
    zone = ZoneInfo(academy.timezone)
    day = timezone.localtime(timezone.now(), zone).date()
    return (
        datetime.combine(day, time.min, zone),
        datetime.combine(day + timedelta(days=1), time.min, zone),
    )


def lead_states(academy) -> dict[str, Q]:
    """What ?show= can ask the list of leads for."""
    start, end = today(academy)
    return {
        "open": OPEN,
        "unassigned": OPEN & Q(assigned_to=None),
        "not_called": OPEN & Q(last_call_at=None),
        "overdue": Q(next_follow_up_at__lt=timezone.now()),
        "today": Q(next_follow_up_at__gte=start, next_follow_up_at__lt=end),
        "upcoming": Q(next_follow_up_at__gte=end),
        "unread": Q(wa_unread=True),
        "won": Q(stage__kind=Stage.Kind.WON),
        "lost": Q(stage__kind=Stage.Kind.LOST),
    }


def by_stage(leads: QuerySet[Lead]) -> list[dict]:
    """How many of these leads are in each stage."""
    counts = dict(leads.order_by().values_list("stage").annotate(Count("pk")))
    return [
        {"id": s.public_id, "name": s.name, "kind": s.kind, "leads": counts.get(s.pk, 0)}
        for s in Stage.objects.all()
    ]


def call_states(academy) -> dict[str, Q]:
    start, _ = today(academy)
    return {
        "today": Q(created_at__gte=start),
        "connected": Q(call_status=CallStatus.CONNECTED),
        "call_back": Q(call_status=CallStatus.CALL_BACK),
        "not_reached": Q(
            call_status__in=[CallStatus.NO_ANSWER, CallStatus.BUSY, CallStatus.SWITCHED_OFF]
        ),
    }


def dashboard(membership) -> dict:
    """The numbers on the first screen. A fixed number of queries, however many leads there are."""
    academy = membership.academy
    leads, (start, _) = leads_for(membership), today(academy)
    states = lead_states(academy)
    month_ago = timezone.now() - timedelta(days=30)
    numbers = leads.order_by().aggregate(
        new_today=Count("pk", filter=Q(created_at__gte=start)),
        joined_30_days=Count("pk", filter=states["won"] & Q(closed_at__gte=month_ago)),
        **{k: Count("pk", filter=states[k]) for k in ("open", "unassigned", "overdue", "today")},
    )
    calls = calls_for(membership).filter(created_at__gte=start).order_by()
    numbers["calls_today"] = calls.count()
    sources = (
        leads.filter(created_at__gte=month_ago)
        .order_by()
        .values_list("source")
        .annotate(n=Count("pk"))
        .order_by("-n", "source")
    )
    return {
        "numbers": numbers,
        "stages": by_stage(leads),
        "sources": [{"source": s, "name": Source(s).label, "leads": n} for s, n in sources],
    }
