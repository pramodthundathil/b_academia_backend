"""WhatsApp for each academy: its own number, its own templates, and the chats with its leads."""

import re
from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from common import audit
from common.background import run_in_background
from common.context import tenant_context
from common.exceptions import BusinessError
from crm import meta, whatsapp_api
from crm.models import (
    Activity,
    Lead,
    Source,
    Stage,
    WhatsAppAccount,
    WhatsAppMessage,
    WhatsAppTemplate,
)
from crm.services import _check_agent, _log, _tell_assigned, _tell_managers, key_of, working
from crm.stages import first_stage
from notifications.models import Notification
from notifications.services import tell
from rbac.models import Membership

Status = WhatsAppMessage.Status
WINDOW = timedelta(hours=24)  # WhatsApp's rule: after this, only templates
VARIABLE = re.compile(r"\{\{\s*(\w+)\s*\}\}")
PLAIN_BUTTONS = {"QUICK_REPLY", "PHONE_NUMBER", "URL"}
FILES = {"image": "Picture", "video": "Video", "audio": "Voice or audio", "document": "File",
         "sticker": "Sticker"}  # fmt: skip


# --- the academy's number -----------------------------------------------------------
def callback_url(account: WhatsAppAccount) -> str:
    return f"{settings.SITE_URL}/api/v1/webhooks/whatsapp/{account.token}/"


def connect(member: Membership, **data) -> WhatsAppAccount:
    """Save the academy's own number after asking WhatsApp whether everything is right."""
    academy = member.academy
    account = WhatsAppAccount.objects.filter(academy=academy).first()
    account = account or WhatsAppAccount(academy=academy)
    old_number = account.phone_number_id
    for secret in ("access_token", "app_secret"):
        if not data.get(secret):
            data.pop(secret, None)  # left empty: keep the one we have
    for name, value in data.items():
        setattr(account, name, value)
    if not (account.access_token and account.app_secret):
        raise BusinessError("Enter the access token and the app secret.")
    if account.assign_to:
        _check_agent(account.assign_to)
    taken = WhatsAppAccount.objects.all_tenants().filter(phone_number_id=account.phone_number_id)
    if taken.exclude(pk=account.pk).exists():
        raise BusinessError("This number is connected to another academy.")
    about = whatsapp_api.number(account)
    found = whatsapp_api.templates(account)
    account.display_number = str(about.get("display_phone_number", ""))[:30]
    account.verified_name = str(about.get("verified_name", ""))[:150]
    account.problem = ""
    with transaction.atomic():
        account.save()
        _keep_templates(account, found)
        if old_number and old_number != account.phone_number_id:
            # Who wrote to the old number has not written to this one.
            Lead.objects.exclude(wa_inbound_at=None, wa_user_id="").update(
                wa_inbound_at=None, wa_user_id=""
            )
        audit.record("whatsapp.connected", account, actor=member.user, academy=academy)
    # After saving, because Meta checks our address while it answers this.
    try:
        whatsapp_api.subscribe(account, callback_url(account))
    except meta.MetaError as e:
        account.problem = f"Messages from customers will not arrive. {e}"[:300]
        account.save(update_fields=["problem", "updated_at"])
    return account


def disconnect(account: WhatsAppAccount, *, actor) -> None:
    """The chats stay with the leads."""
    try:
        whatsapp_api.unsubscribe(account)
    except meta.MetaError:
        pass  # without the account on our side, its messages are refused anyway
    audit.record("whatsapp.disconnected", account, actor=actor, academy=account.academy)
    account.delete()


# --- templates -------------------------------------------------------------------------
def sync_templates(account: WhatsAppAccount) -> int:
    found = whatsapp_api.templates(account)
    with transaction.atomic():
        _keep_templates(account, found)
    return len(found)


def _keep_templates(account: WhatsAppAccount, found: list[dict]) -> None:
    rows = {(r.name, r.language): r for r in (_read_template(account, t) for t in found)}
    WhatsAppTemplate.objects.bulk_create(
        rows.values(),
        update_conflicts=True,
        unique_fields=["account", "name", "language"],
        update_fields=[
            "category", "status", "header", "body", "footer", "variables", "is_named", "blocked",
            "updated_at",
        ],
    )  # fmt: skip
    gone = [
        pk
        for pk, name, language in WhatsAppTemplate.objects.filter(account=account).values_list(
            "pk", "name", "language"
        )
        if (name, language) not in rows
    ]
    WhatsAppTemplate.objects.filter(pk__in=gone).delete()
    WhatsAppAccount.objects.filter(pk=account.pk).update(templates_synced_at=timezone.now())


def _read_template(account: WhatsAppAccount, data: dict) -> WhatsAppTemplate:
    """`blocked` says why a template cannot be sent from here, when that is so."""
    row = WhatsAppTemplate(
        academy_id=account.academy_id,
        account=account,
        name=data["name"],
        language=data["language"],
        category=str(data.get("category", "")).lower()[:20],
        status=str(data.get("status", "")).lower()[:20],
        is_named=str(data.get("parameter_format", "")).upper() == "NAMED",
        variables=[],
    )
    if row.category == "authentication":
        row.blocked = "Sign-in codes cannot be sent from here."
    for part in data.get("components") or []:
        kind, text = part.get("type", "").upper(), part.get("text") or ""
        if kind == "HEADER" and part.get("format", "TEXT").upper() != "TEXT":
            row.blocked = "It has a picture or file at the top, which cannot be sent from here yet."
        elif kind in ("HEADER", "BODY"):
            setattr(row, kind.lower(), text)
            names = list(dict.fromkeys(VARIABLE.findall(text)))
            row.variables += [{"where": kind.lower(), "name": n} for n in names]
        elif kind == "FOOTER":
            row.footer = text
        elif kind == "BUTTONS":
            for b in part.get("buttons") or []:
                if b.get("type", "").upper() not in PLAIN_BUTTONS or "{{" in str(b.get("url", "")):
                    row.blocked = "It has a button that cannot be filled in from here yet."
        else:
            row.blocked = "This kind of template cannot be sent from here yet."
    return row


# --- sending -----------------------------------------------------------------------------
def address_of(lead: Lead) -> dict:
    """Their number with its country code, or WhatsApp's own id for people who hide it."""
    digits = "".join(c for c in lead.phone if c in "0123456789").lstrip("0")
    if len(digits) == 10 and not lead.phone.strip().startswith("+"):
        if lead.academy.country.strip().lower() != "india":
            raise BusinessError("Add the country code to this lead's phone number first.")
        digits = f"91{digits}"
    if len(digits) >= 8:
        return {"to": digits}
    if lead.wa_user_id:
        return {"recipient": lead.wa_user_id}
    raise BusinessError("This lead has no phone number.")


def open_until(lead: Lead) -> datetime | None:
    until = lead.wa_inbound_at and lead.wa_inbound_at + WINDOW
    return until if until and until > timezone.now() else None


def _queue(lead: Lead, *, actor: Membership, text: str, **extra) -> WhatsAppMessage:
    if not WhatsAppAccount.objects.filter(academy_id=lead.academy_id).exists():
        raise BusinessError("Your academy's WhatsApp is not connected.")
    address_of(lead)
    message = WhatsAppMessage.objects.create(
        academy_id=lead.academy_id,
        lead=lead,
        is_ours=True,
        text=text,
        status=Status.QUEUED,
        by_user=actor.user,
        **extra,
    )
    Lead.objects.filter(pk=lead.pk).update(wa_last_at=timezone.now())
    from crm.tasks import deliver_whatsapp

    transaction.on_commit(lambda: run_in_background(deliver_whatsapp, message.pk))
    return message


@transaction.atomic
def send_text(lead: Lead, *, actor: Membership, text: str) -> WhatsAppMessage:
    if not open_until(lead):
        raise BusinessError(
            "They have not written in the last 24 hours, so WhatsApp allows only a template."
        )
    return _queue(lead, actor=actor, text=text)


@transaction.atomic
def send_template(
    lead: Lead, *, actor: Membership, template: WhatsAppTemplate, values: list[str]
) -> WhatsAppMessage:
    if template.status != "approved":
        raise BusinessError("WhatsApp has not approved this template.")
    if template.blocked:
        raise BusinessError(template.blocked)
    values = [" ".join(v.split()) for v in values]  # WhatsApp refuses line breaks here
    if len(values) != len(template.variables) or not all(values):
        raise BusinessError("Fill in every blank of the template.")
    filled = {(v["where"], v["name"]): x for v, x in zip(template.variables, values, strict=True)}
    components, shown = [], []
    for where in ("header", "body"):
        wanted = [v["name"] for v in template.variables if v["where"] == where]
        if wanted:
            components.append(
                {
                    "type": where,
                    "parameters": [
                        {
                            "type": "text",
                            "text": filled[where, name],
                            **({"parameter_name": name} if template.is_named else {}),
                        }
                        for name in wanted
                    ],
                }
            )
        words = VARIABLE.sub(
            lambda m, where=where: filled[where, m.group(1)], getattr(template, where)
        )
        shown.append(words)
    return _queue(
        lead,
        actor=actor,
        text="\n\n".join(x for x in [*shown, template.footer] if x),
        template_name=template.name,
        template={
            "name": template.name,
            "language": {"code": template.language},
            "components": components,
        },
    )


def deliver(pk: int) -> bool:
    """Hand one message to WhatsApp. Whoever marks it first sends it, so it goes out once."""
    messages = WhatsAppMessage.objects.all_tenants()
    if not messages.filter(pk=pk, status=Status.QUEUED).update(
        status=Status.SENDING, updated_at=timezone.now()
    ):
        return False
    message = messages.select_related("lead__academy").get(pk=pk)
    account = WhatsAppAccount.objects.all_tenants().filter(academy_id=message.academy_id).first()
    try:
        if account is None:
            raise BusinessError("Your academy's WhatsApp is not connected.")
        content = (
            {"type": "template", "template": message.template}
            if message.template
            else {"type": "text", "text": {"body": message.text, "preview_url": False}}
        )
        wa_id = whatsapp_api.send_message(
            account,
            {
                **address_of(message.lead),
                **content,
                # Comes back with every status, even one that overtakes this answer.
                "biz_opaque_callback_data": str(message.public_id),
            },
        )
    except BusinessError as e:
        code = getattr(e, "code", None)
        error = whatsapp_api.NO_ANSWER if code == 0 else str(e)
        messages.filter(pk=pk, status=Status.SENDING).update(
            status=Status.FAILED, error=error[:300], updated_at=timezone.now()
        )
        if account and code == meta.EXPIRED:
            WhatsAppAccount.objects.all_tenants().filter(pk=account.pk).update(
                problem="WhatsApp no longer accepts the access token. Enter a new one."
            )
        return False
    messages.filter(pk=pk).update(wa_id=wa_id)
    messages.filter(pk=pk, status=Status.SENDING).update(
        status=Status.SENT, updated_at=timezone.now()
    )
    return True


def deliver_waiting() -> int:
    """Messages whose task got lost. One that was being sent is not repeated: it may have gone."""
    now = timezone.now()
    messages = WhatsAppMessage.objects.all_tenants()
    messages.filter(status=Status.SENDING, updated_at__lt=now - timedelta(minutes=10)).update(
        status=Status.FAILED, error=whatsapp_api.NO_ANSWER
    )
    waiting = messages.filter(status=Status.QUEUED, created_at__lt=now - timedelta(minutes=2))
    return sum(deliver(pk) for pk in list(waiting.order_by("pk").values_list("pk", flat=True)[:50]))


# --- what WhatsApp tells us -----------------------------------------------------------------
def account_for(token: str) -> WhatsAppAccount | None:
    """The one place a WhatsApp message's academy is found, from the address it came to."""
    return (
        WhatsAppAccount.objects.all_tenants()
        .filter(token=token)
        .exclude(academy__status="cancelled")
        .select_related("academy")
        .first()
    )


@transaction.atomic
def take(account: WhatsAppAccount, data: dict) -> None:
    """Messages from customers, and what became of ours. The same one may come twice."""
    with tenant_context(account.academy_id):
        # One at a time for each academy, so two messages cannot make two leads.
        account = (
            WhatsAppAccount.objects.select_for_update(of=("self",))
            .select_related("academy", "assign_to__user", "assign_to__role")
            .get(pk=account.pk)
        )
        for entry in data.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value") or {}
                number = str((value.get("metadata") or {}).get("phone_number_id", ""))
                if change.get("field") != "messages" or number != account.phone_number_id:
                    continue  # another number of the same business
                for status in value.get("statuses") or []:
                    _take_status(status)
                people = value.get("contacts") or []
                for message in value.get("messages") or []:
                    _take_message(account, message, people)


def _take_status(data: dict) -> None:
    status = data.get("status", "")
    error = ""
    if status == "failed":
        first = (data.get("errors") or [{}])[0]
        details = (first.get("error_data") or {}).get("details")
        error = str(details or first.get("title") or "WhatsApp could not deliver it.")[:300]
    # Never backwards: they can arrive in any order.
    before = {
        "sent": [Status.SENDING],
        "delivered": [Status.SENDING, Status.SENT],
        "read": [Status.SENDING, Status.SENT, Status.DELIVERED],
        "failed": [Status.SENDING, Status.SENT],
    }.get(status)
    if before is None:
        return
    match = Q(wa_id=str(data["id"]))
    if re.fullmatch(r"[0-9a-f-]{36}", ours := str(data.get("biz_opaque_callback_data", ""))):
        match |= Q(public_id=ours)
    WhatsAppMessage.objects.filter(match, is_ours=True, status__in=before).update(
        status=status, error=error, updated_at=timezone.now()
    )


def words_of(message: dict) -> str:
    """What a message says. Files are named, not downloaded."""
    kind = str(message.get("type", ""))
    part = message.get(kind) or {}
    if kind == "text":
        return str(part.get("body", ""))
    if kind == "button":
        return str(part.get("text", ""))
    if kind == "interactive":
        reply = part.get("button_reply") or part.get("list_reply") or {}
        return str(reply.get("title") or "[Answer to a form]")
    if kind == "reaction":
        return f"Reacted {part['emoji']}" if part.get("emoji") else "Took back a reaction"
    if kind == "location":
        return f"[Location] {part.get('latitude')}, {part.get('longitude')}"
    if kind in FILES:
        note = part.get("caption") or part.get("filename") or ""
        return f"[{FILES[kind]}] {note}".strip()
    return "[A message that cannot be shown here. Open WhatsApp to see it.]"


def _find(user_id: str, phone: str) -> Lead | None:
    """An open lead first, then the latest closed one: a student who writes is not a new lead."""
    match = Q()
    if user_id:
        match |= Q(wa_user_id=user_id)
    if key := key_of(phone):
        match |= Q(phone_key=key)
    if not match:
        return None
    found = Lead.objects.filter(match).select_related("stage", "assigned_to__user")
    return found.filter(stage__kind=Stage.Kind.OPEN).first() or found.first()


def _take_message(account: WhatsAppAccount, message: dict, people: list[dict]) -> None:
    wa_id = str(message["id"])
    if WhatsAppMessage.objects.filter(wa_id=wa_id).exists():
        return
    phone, user_id = str(message.get("from") or ""), str(message.get("from_user_id") or "")
    if not (phone or user_id):
        return
    person = next(
        (
            p
            for p in people
            if (phone and p.get("wa_id") == phone) or (user_id and p.get("user_id") == user_id)
        ),
        {},
    )
    profile = person.get("profile") or {}
    now = timezone.now()
    try:
        at = min(now, datetime.fromtimestamp(int(message["timestamp"]), UTC))
    except (KeyError, ValueError, OverflowError):
        at = now
    text = words_of(message)[:5000]
    lead = _find(user_id, phone)
    is_new = lead is None
    if is_new:
        number = f"+{phone}"[:20] if phone else ""
        name = profile.get("name") or profile.get("username") or number or "WhatsApp lead"
        lead = Lead.objects.create(
            academy=account.academy,
            name=name[:150],
            phone=number,
            phone_key=key_of(number),
            source=Source.WHATSAPP,
            stage=first_stage(),
            assigned_to=working(account.assign_to),
        )
        _log(lead, Activity.Kind.ENQUIRY, f"WhatsApp\n{text}")
    WhatsAppMessage.objects.create(
        academy=account.academy, lead=lead, text=text, wa_id=wa_id, status=Status.RECEIVED
    )
    was_unread = lead.wa_unread
    lead.wa_user_id = user_id or lead.wa_user_id
    lead.wa_inbound_at = max(at, lead.wa_inbound_at or at)
    lead.wa_last_at, lead.wa_unread = now, True
    if not lead.phone and phone:
        lead.phone, lead.phone_key = f"+{phone}"[:20], key_of(phone)
    lead.save()
    if is_new:
        _tell_assigned(lead) if lead.assigned_to else _tell_managers(lead)
    elif not was_unread and lead.assigned_to:  # once, not for every line they type
        tell(
            [lead.assigned_to],
            academy_id=lead.academy_id,
            kind=Notification.Kind.LEAD,
            title=f"WhatsApp from {lead.name}",
            body=text[:200],
            link=f"/crm/leads/{lead.public_id}?tab=whatsapp",
            email=False,
        )


def mark_read(lead: Lead) -> None:
    Lead.objects.filter(pk=lead.pk, wa_unread=True).update(wa_unread=False)
