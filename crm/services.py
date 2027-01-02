"""Everything that changes a lead. Each change leaves an entry in the lead's history."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from common import audit
from common.context import tenant_context
from common.exceptions import BusinessError
from courses.models import Course
from crm.models import Activity, CallStatus, FollowUp, Integration, Lead, Source, Stage, new_token
from crm.selectors import OPEN, sees_all, today
from crm.stages import first_stage
from home_auth.models import UserManager
from notifications.models import Notification
from notifications.services import tell
from rbac.members import add_people
from rbac.models import Membership
from rbac.selectors import role_permissions

Kind = Activity.Kind
FIELDS = ["name", "phone", "email", "source", "course"]
MAX_NOTE = 2000
NO_TIME_EARLY = timedelta(hours=15)


def key_of(phone: str) -> str:
    """The last ten digits, so +91 98765 43210 and 09876543210 are the same person."""
    digits = "".join(c for c in phone if c in "0123456789")
    return digits[-10:] if len(digits) >= 7 else ""


def _log(lead: Lead, kind: str, text: str = "", *, actor=None, **extra) -> Activity:
    return Activity.objects.create(
        academy_id=lead.academy_id, lead=lead, kind=kind, text=text, by_user=actor, **extra
    )


def _same_person(phone: str, email: str) -> Q | None:
    match = Q()
    if key := key_of(phone):
        match |= Q(phone_key=key)
    if email:
        match |= Q(email=email)
    return match or None


def find_open(phone: str, email: str, *, but: Lead | None = None) -> Lead | None:
    """An open lead with this phone number or email."""
    same = _same_person(phone, email)
    if same is None:
        return None
    return Lead.objects.filter(OPEN, same).exclude(pk=but and but.pk).order_by("id").first()


def _refuse_duplicate(phone: str, email: str, *, but: Lead | None = None) -> None:
    found = find_open(phone, email, but=but)
    if found:
        who = found.assigned_to.user.full_name if found.assigned_to else "nobody yet"
        raise BusinessError(
            f"There is already an open lead with this phone number or email, given to {who}."
        )


def _check_agent(member: Membership) -> None:
    if member.status != Membership.Status.ACTIVE or "lead.view" not in role_permissions(
        member.role
    ):
        raise BusinessError("This person cannot open leads. Check their role first.")


def working(agent: Membership | None) -> Membership | None:
    """None if they left: a lead is better with nobody than hidden with them."""
    active = agent and agent.status == Membership.Status.ACTIVE
    return agent if active and "lead.view" in role_permissions(agent.role) else None


def _tell_assigned(lead: Lead, actor=None) -> None:
    member = lead.assigned_to
    if member and member.user != actor:
        tell(
            [member],
            academy_id=lead.academy_id,
            kind=Notification.Kind.LEAD,
            title=f"New lead for you: {lead.name}",
            body=f"From {lead.get_source_display()}.",
            link=f"/crm/leads/{lead.public_id}",
            email=False,
        )


@transaction.atomic
def create_lead(
    academy, *, actor: Membership, assigned_to: Membership | None = None, note: str = "", **data
) -> Lead:
    data["email"] = UserManager.clean_email(data.get("email", ""))
    _refuse_duplicate(data.get("phone", ""), data["email"])
    if "lead.assign" not in role_permissions(actor.role):
        # Without this, someone who sees only their own leads would lose the one they just added.
        assigned_to = None if sees_all(actor) else actor
    if assigned_to:
        _check_agent(assigned_to)
    lead = Lead.objects.create(
        academy=academy,
        stage=first_stage(),
        assigned_to=assigned_to,
        phone_key=key_of(data.get("phone", "")),
        created_by=actor.user,
        **data,
    )
    _log(lead, Kind.CREATED, note, actor=actor.user)
    _tell_assigned(lead, actor.user)
    return lead


@transaction.atomic
def update_lead(lead: Lead, *, actor: Membership, **data) -> Lead:
    if "email" in data:
        data["email"] = UserManager.clean_email(data["email"])
    before = audit.snapshot(lead, FIELDS)
    for name, value in data.items():
        setattr(lead, name, value)
    if not (lead.phone or lead.email or lead.wa_user_id):
        raise BusinessError("A lead needs a phone number or an email.")
    old_key, lead.phone_key = lead.phone_key, key_of(lead.phone)
    if old_key and old_key != lead.phone_key:  # someone else's number has not written to us
        lead.wa_inbound_at, lead.wa_user_id = None, ""
    if lead.stage.kind == Stage.Kind.OPEN:
        _refuse_duplicate(lead.phone, lead.email, but=lead)
    lead.save()
    audit.record_update("lead.updated", lead, before, actor=actor.user, academy=lead.academy)
    return lead


@transaction.atomic
def assign_lead(lead: Lead, *, actor: Membership, to: Membership | None) -> Lead:
    if to and to.pk == lead.assigned_to_id:
        return lead
    if to:
        _check_agent(to)
    lead.assigned_to = to
    lead.save(update_fields=["assigned_to", "updated_at"])
    _log(lead, Kind.ASSIGNED, to.user.full_name if to else "Nobody", actor=actor.user)
    _tell_assigned(lead, actor.user)
    return lead


@transaction.atomic
def assign_leads(leads: list[Lead], *, actor: Membership, to: Membership | None) -> int:
    """Give many at once. The person is told once, not once for each lead."""
    if to:
        _check_agent(to)
    leads = [lead for lead in leads if lead.assigned_to_id != (to and to.pk)]
    if len(leads) == 1:
        assign_lead(leads[0], actor=actor, to=to)
    elif leads:
        Lead.objects.filter(pk__in=[lead.pk for lead in leads]).update(
            assigned_to=to, updated_at=timezone.now()
        )
        name = to.user.full_name if to else "Nobody"
        Activity.objects.bulk_create(
            Activity(
                academy_id=lead.academy_id, lead=lead, kind=Kind.ASSIGNED, text=name,
                by_user=actor.user,
            )
            for lead in leads
        )  # fmt: skip
        if to and to.pk != actor.pk:
            tell(
                [to],
                academy_id=to.academy_id,
                kind=Notification.Kind.LEAD,
                title=f"{len(leads)} new leads for you",
                body=f"Given to you by {actor.user.full_name}.",
                link="/crm/leads",
                email=False,
            )
    return len(leads)


def _move(lead: Lead, stage: Stage, *, actor, reason: str = "") -> None:
    """Change the stage. A closed lead has nothing left to follow up."""
    old, lead.stage = lead.stage, stage
    lead.lost_reason = reason if stage.kind == Stage.Kind.LOST else ""
    if stage.kind == Stage.Kind.OPEN:
        lead.closed_at = None
    else:
        lead.closed_at = timezone.now()
        lead.next_follow_up_at = lead.reminded_at = None
    lead.save()
    entry = _log(
        lead,
        Kind.STAGE,
        f"{old.name} → {stage.name}" + (f"\n{reason}" if reason else ""),
        actor=actor,
    )
    if stage.kind != Stage.Kind.OPEN:
        _next_follow_up(lead, entry, FollowUp.Status.CANCELLED)


@transaction.atomic
def move_lead(lead: Lead, *, actor: Membership, stage: Stage, reason: str = "") -> Lead:
    if stage.pk == lead.stage_id:
        return lead
    if stage.kind == Stage.Kind.LOST and not reason:
        raise BusinessError("Say why this lead was lost.")
    if stage.kind == Stage.Kind.OPEN and lead.stage.kind != Stage.Kind.OPEN:
        _refuse_duplicate(lead.phone, lead.email, but=lead)
    _move(lead, stage, actor=actor.user, reason=reason)
    return lead


@transaction.atomic
def move_leads(leads: list[Lead], *, actor: Membership, stage: Stage, reason: str = "") -> int:
    """All of them, or none when one cannot be moved."""
    leads = [lead for lead in leads if lead.stage_id != stage.pk]
    for lead in leads:
        try:
            move_lead(lead, actor=actor, stage=stage, reason=reason)
        except BusinessError as error:
            raise BusinessError(f"{lead.name}: {error} No lead was moved.") from error
    return len(leads)


def _plan(lead: Lead, at: datetime | None, on: date | None) -> None:
    """`at` is a day and time; `on` is a day without a time."""
    has_time = on is None
    if on:
        at = datetime.combine(on, time(23, 59, 59), ZoneInfo(lead.academy.timezone))
    if at and lead.stage.kind != Stage.Kind.OPEN:
        raise BusinessError("This lead is closed. Move it to an open stage first.")
    # Any time today is fine: "now" has already passed when it is saved.
    if at and at < today(lead.academy)[0]:
        raise BusinessError("Choose today or a later day for the follow-up.")
    lead.next_follow_up_at, lead.follow_up_has_time, lead.reminded_at = at, has_time, None


def _next_follow_up(lead: Lead, entry: Activity, ended: str) -> None:
    """This entry in the history ends the open follow-up, and starts the one now on the lead.
    Call it after saving the lead: that makes two people at the same moment wait for each other."""
    now = FollowUp.objects.filter(lead=lead, status=FollowUp.Status.PLANNED).first()
    if now:
        now.status, now.ended_in = ended, entry
        if ended == FollowUp.Status.DONE:
            zone = ZoneInfo(lead.academy.timezone)
            days = entry.created_at.astimezone(zone).date() - now.due_at.astimezone(zone).date()
            now.days_late = max(0, days.days)
        now.save()
    if lead.next_follow_up_at:
        FollowUp.objects.create(
            academy_id=lead.academy_id,
            lead=lead,
            due_at=lead.next_follow_up_at,
            has_time=lead.follow_up_has_time,
            planned_in=entry,
        )


@transaction.atomic
def plan_follow_up(
    lead: Lead, *, actor: Membership, at=None, on: date | None = None, note: str = ""
) -> Lead:
    """Set when to contact them next. Neither means there is nothing more to do for now."""
    _plan(lead, at, on)
    lead.save()
    planned = bool(at or on)
    entry = _log(
        lead, Kind.FOLLOW_UP, note or ("Planned" if planned else "Cleared"), actor=actor.user
    )
    _next_follow_up(lead, entry, FollowUp.Status.MOVED if planned else FollowUp.Status.CANCELLED)
    return lead


@transaction.atomic
def finish_follow_up(
    lead: Lead,
    *,
    actor: Membership,
    note: str = "",
    next_follow_up_at=None,
    next_follow_up_on: date | None = None,
) -> Lead:
    """Done without a phone call: by message, or in person. Can plan the next one."""
    lead = Lead.objects.select_for_update().get(pk=lead.pk)
    if not lead.next_follow_up_at:
        raise BusinessError("No follow-up is planned for this lead.")
    _plan(lead, next_follow_up_at, next_follow_up_on)
    lead.save()
    entry = _log(lead, Kind.FOLLOW_UP, note or "Done", actor=actor.user)
    _next_follow_up(lead, entry, FollowUp.Status.DONE)
    return lead


@transaction.atomic
def log_call(
    lead: Lead,
    *,
    actor: Membership,
    status: str,
    direction: str = Activity.Direction.OUTGOING,
    duration_minutes: int | None = None,
    note: str = "",
    next_follow_up_at=None,
    next_follow_up_on: date | None = None,
) -> Activity:
    """Record a call. It settles the follow-up that was due, and can plan the next one."""
    if status == CallStatus.CALL_BACK and not (next_follow_up_at or next_follow_up_on):
        raise BusinessError("Choose when to call back.")
    _plan(lead, next_follow_up_at, next_follow_up_on)
    lead.last_call_status, lead.last_call_at = status, timezone.now()
    lead.save()
    entry = _log(
        lead,
        Kind.CALL,
        note,
        actor=actor.user,
        call_status=status,
        direction=direction,
        duration_minutes=duration_minutes,
    )
    _next_follow_up(lead, entry, FollowUp.Status.DONE)
    return entry


def add_note(lead: Lead, *, actor: Membership, note: str) -> Activity:
    return _log(lead, Kind.NOTE, note, actor=actor.user)


@transaction.atomic
def convert(lead: Lead, *, actor: Membership) -> Lead:
    """Invite the lead as a student, or link the student they already are, and mark it won."""
    lead = Lead.objects.select_for_update().get(pk=lead.pk)
    if lead.student_id:
        raise BusinessError("This lead is already a student.")
    if not lead.email:
        raise BusinessError("Add an email address first. The student signs in with it.")
    student = (
        Membership.objects.select_related("role", "user").filter(user__email=lead.email).first()
    )
    if student is None:
        person = {"full_name": lead.name, "email": lead.email, "phone": lead.phone}
        [student] = add_people(lead.academy, actor=actor, kind="student", people=[person])
    elif student.role.base_type != "student":
        raise BusinessError("This email belongs to someone who works at your academy.")
    lead.student = student
    won = Stage.objects.get(kind=Stage.Kind.WON)
    if lead.stage_id == won.pk:
        lead.save()
    else:
        _move(lead, won, actor=actor.user)
    _log(lead, Kind.CONVERTED, actor=actor.user)
    return lead


@transaction.atomic
def delete_lead(lead: Lead, *, actor: Membership) -> None:
    audit.record("lead.deleted", lead, actor=actor.user, academy=lead.academy)
    lead.delete()


@transaction.atomic
def import_leads(academy, *, actor: Membership, rows: list[dict]) -> dict:
    """Add many leads at once. People who are already open leads are skipped, not repeated."""
    phones, emails = set(), set()
    for phone_key, email in (
        Lead.objects.filter(OPEN)
        .filter(
            Q(phone_key__in=[k for r in rows if (k := key_of(r.get("phone", "")))])
            | Q(email__in=[r["email"] for r in rows if r.get("email")])
        )
        .values_list("phone_key", "email")
    ):
        phones.add(phone_key)
        emails.add(email)
    stage, new = first_stage(), []
    owner = None if sees_all(actor) else actor
    for row in rows:
        key, email = key_of(row.get("phone", "")), row.get("email", "")
        if (key and key in phones) or (email and email in emails):
            continue
        phones.add(key)
        emails.add(email)
        new.append(
            Lead(
                academy=academy, name=row["name"], phone=row.get("phone", ""), phone_key=key,
                email=email, source=row.get("source") or Source.OTHER, stage=stage,
                assigned_to=owner, created_by=actor.user,
            )
        )  # fmt: skip
    Lead.objects.bulk_create(new)
    Activity.objects.bulk_create(
        [
            Activity(
                academy=academy, lead=lead, kind=Kind.CREATED, text="Imported", by_user=actor.user
            )
            for lead in new
        ]
    )
    result = {"created": len(new), "skipped": len(rows) - len(new)}
    audit.record("lead.imported", academy, actor=actor.user, academy=academy, after=result)
    return result


# --- leads that arrive by themselves --------------------------------------------------
def save_integration(integration: Integration, *, actor, **data) -> Integration:
    is_new = integration.pk is None
    before = {} if is_new else audit.snapshot(integration, ["name", "source", "is_active"])
    for name, value in data.items():
        setattr(integration, name, value)
    if data.get("assign_to"):
        _check_agent(data["assign_to"])
    integration.save()
    if is_new:
        audit.record(
            "crm_integration.created", integration, actor=actor, academy=integration.academy
        )
    else:
        audit.record_update(
            "crm_integration.updated", integration, before, actor=actor, academy=integration.academy
        )
    return integration


def renew_token(integration: Integration, *, actor) -> Integration:
    """A new address. The old one stops working at once."""
    integration.token = new_token()
    integration.save(update_fields=["token", "updated_at"])
    audit.record("crm_integration.renewed", integration, actor=actor, academy=integration.academy)
    return integration


def delete_integration(integration: Integration, *, actor) -> None:
    audit.record("crm_integration.deleted", integration, actor=actor, academy=integration.academy)
    integration.delete()


def integration_for(token: str) -> Integration | None:
    """The one place a lead's academy is found from an address instead of a sign-in."""
    return (
        Integration.objects.all_tenants()
        .filter(token=token, is_active=True, page_id="")
        .select_related("academy")
        .first()
    )


@transaction.atomic
def receive(integration: Integration, data: dict) -> Lead | None:
    """Keep an enquiry. Someone who is an open lead already gets a line in their history, not a
    second lead. Returns None when this same enquiry was received before."""
    with tenant_context(integration.academy_id):
        # Two at the same moment wait for each other, so they cannot both become new leads.
        integration = (
            Integration.objects.select_for_update(of=("self",))
            .select_related("academy", "assign_to__user", "assign_to__role")
            .get(pk=integration.pk)
        )
        reference = f"{integration.pk}:{data['reference']}" if data.get("reference") else ""
        if reference and Activity.objects.filter(reference=reference).exists():
            return None
        email = UserManager.clean_email(data.get("email", ""))
        wanted = data.get("course", "")
        course = (
            Course.objects.filter(title__iexact=wanted, status="published").first()
            if wanted
            else None
        )
        text = data.get("message", "")
        if wanted and not course:
            text = f"Course: {wanted}\n{text}".strip()
        lead = find_open(data.get("phone", ""), email)
        is_new = lead is None
        if is_new:
            lead = Lead.objects.create(
                academy=integration.academy,
                name=data["name"],
                phone=data.get("phone", ""),
                phone_key=key_of(data.get("phone", "")),
                email=email,
                source=data.get("source") or integration.source,
                course=course,
                stage=first_stage(),
                assigned_to=working(integration.assign_to),
            )
        _log(lead, Kind.ENQUIRY, f"{integration.name}\n{text}".strip(), reference=reference)
        Integration.objects.filter(pk=integration.pk).update(
            received=F("received") + 1, last_received_at=timezone.now()
        )
        if is_new and lead.assigned_to:
            _tell_assigned(lead)
        elif is_new:
            _tell_managers(lead)
        return lead


def _tell_managers(lead: Lead) -> None:
    """Nobody has this lead yet: tell those who can give it to someone."""
    managers = Membership.objects.filter(
        status=Membership.Status.ACTIVE,
        user__is_active=True,
        role__permissions__codename="lead.assign",
    )
    tell(
        managers,
        academy_id=lead.academy_id,
        kind=Notification.Kind.LEAD,
        title=f"New lead: {lead.name}",
        body=f"From {lead.get_source_display()}. Nobody has it yet.",
        link=f"/crm/leads/{lead.public_id}",
        email=False,
    )


@transaction.atomic
def send_due_reminders(limit: int = 500) -> int:
    """Tell people about follow-ups whose time has come. Each is told once. One without a time is
    told at nine in the morning, 15 hours before its day ends."""
    now = timezone.now()
    due = list(
        Lead.objects.all_tenants()
        .select_for_update(of=("self",), skip_locked=True)
        .filter(next_follow_up_at__lte=now + NO_TIME_EARLY, reminded_at__isnull=True)
        .filter(Q(next_follow_up_at__lte=now) | Q(follow_up_has_time=False))
        .exclude(academy__status__in=["suspended", "cancelled"])
        .select_related("assigned_to")
        .order_by("next_follow_up_at")[:limit]
    )
    for lead in due:
        if lead.assigned_to and lead.assigned_to.status == Membership.Status.ACTIVE:
            tell(
                [lead.assigned_to],
                academy_id=lead.academy_id,
                kind=Notification.Kind.LEAD,
                title=f"Follow up {'now' if lead.follow_up_has_time else 'today'}: {lead.name}",
                body=lead.phone or lead.email,
                link=f"/crm/leads/{lead.public_id}",
                email=False,
            )
    Lead.objects.all_tenants().filter(pk__in=[x.pk for x in due]).update(reminded_at=now)
    return len(due)
