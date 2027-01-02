"""Connecting an academy's Facebook Pages, and bringing in the leads of their ads."""

import logging
from datetime import timedelta

from django.core import signing
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

from common import audit
from common.background import run_in_background
from common.context import tenant_context
from common.exceptions import BusinessError
from crm import meta
from crm.models import Integration, MetaLead, Source
from crm.services import MAX_NOTE, key_of, receive
from rbac.models import Membership

logger = logging.getLogger(__name__)
SALT = "meta-connect"
MAX_ATTEMPTS = 10
LOST_ACCESS = "Facebook no longer lets us read this Page's leads. Connect Facebook again."


def _check_ready() -> None:
    if not meta.is_ready():
        raise BusinessError("Facebook is not set up yet. Please contact B Academia.")


def start(member: Membership) -> str:
    """Where to send this person to allow access. `state` ties the answer to them."""
    _check_ready()
    return meta.sign_in_url(signing.dumps(str(member.public_id), salt=SALT))


def finish(member: Membership, *, code: str, state: str) -> dict:
    """They came back from Facebook: connect every Page they allowed."""
    _check_ready()
    try:
        who = signing.loads(state, salt=SALT, max_age=15 * 60)
    except signing.BadSignature:
        who = None
    if who != str(member.public_id):
        raise BusinessError("This took too long, or was started by someone else. Connect again.")
    pages = meta.pages(meta.user_token(code))
    if not pages:
        raise BusinessError("Facebook shared no Page with us. Connect again and choose your Page.")
    connected, problems = [], []
    for page in pages:
        try:
            _connect(member, page)
            connected.append(page["name"])
        except BusinessError as e:
            problems.append(f"{page['name']}: {e}")
    if not connected:
        raise BusinessError(" ".join(problems))
    return {"connected": connected, "problems": problems}


def _connect(member: Membership, page: dict) -> None:
    academy, page_id = member.academy, str(page["id"])
    # A Page's leads can go to one academy only, so look across all of them.
    item = Integration.objects.all_tenants().filter(page_id=page_id).first()
    if item and item.academy_id != academy.pk:
        raise BusinessError("This Page is connected to another academy.")
    meta.subscribe(page_id, page["access_token"])
    with transaction.atomic():
        item = item or Integration(academy=academy, page_id=page_id, source=Source.FACEBOOK)
        item.name, item.access_token = page["name"][:80], page["access_token"]
        item.problem, item.is_active = "", True
        item.save()
        audit.record("crm_integration.connected", item, actor=member.user, academy=academy)
        # Leads that could not be read while access was lost.
        MetaLead.objects.filter(integration=item, done_at=None).update(
            attempts=0, next_try_at=timezone.now()
        )


def disconnect(item: Integration) -> None:
    """Best effort: without the Page on our side, its messages are ignored anyway."""
    try:
        meta.unsubscribe(item.page_id, item.access_token)
    except meta.MetaError:
        pass


def note_new(found: list[tuple[str, str]]) -> None:
    """Meta told us about leads. Write them down first, then fetch them, so none gets lost."""
    items = {
        i.page_id: i
        for i in Integration.objects.all_tenants()
        .filter(page_id__in={page for page, _ in found}, is_active=True)
        .exclude(academy__status="cancelled")
    }
    with transaction.atomic():
        MetaLead.objects.bulk_create(
            [
                MetaLead(academy_id=items[page].academy_id, integration=items[page], lead_id=lead)
                for page, lead in found
                if page in items
            ],
            ignore_conflicts=True,  # Meta may say the same thing twice
        )
        from crm.tasks import fetch_meta_leads

        transaction.on_commit(lambda: run_in_background(fetch_meta_leads))


def fetch_waiting(limit: int = 200) -> int:
    """Bring in every lead that is waiting. Safe to run at any time, and by several at once."""
    waiting = (
        MetaLead.objects.all_tenants()
        .filter(done_at=None, next_try_at__lte=timezone.now(), attempts__lt=MAX_ATTEMPTS)
        # A suspended academy's leads wait until it is active again.
        .exclude(academy__status__in=["suspended", "cancelled"])
        .order_by("next_try_at", "id")
        .values_list("pk", flat=True)[:limit]
    )
    done = 0
    for pk in list(waiting):
        try:
            done += _fetch(pk)
        except Exception:  # one bad lead must not hold up the rest
            logger.exception("Could not save Meta lead %s", pk)
            _try_later(pk)
    return done


def _try_later(pk: int) -> None:
    row = MetaLead.objects.all_tenants().get(pk=pk)
    row.attempts += 1
    row.next_try_at = timezone.now() + timedelta(minutes=2**row.attempts)
    row.save(update_fields=["attempts", "next_try_at", "updated_at"])


@transaction.atomic
def _fetch(pk: int) -> bool:
    row = (
        MetaLead.objects.all_tenants()
        .select_for_update(of=("self",), skip_locked=True)
        .select_related("integration")
        .filter(pk=pk, done_at=None)
        .first()
    )
    if row is None:
        return False
    item = row.integration
    try:
        found = meta.lead(row.lead_id, item.access_token)
    except meta.MetaError as e:
        _try_later(pk)
        problem = LOST_ACCESS if e.code == meta.EXPIRED else str(e)[:300]
        Integration.objects.all_tenants().filter(pk=item.pk).update(problem=problem)
        return False
    with tenant_context(row.academy_id):
        receive(item, {**answers(found), "reference": row.lead_id})
    row.done_at = timezone.now()
    row.save(update_fields=["done_at", "updated_at"])
    if item.problem:
        Integration.objects.all_tenants().filter(pk=item.pk).update(problem="")
    return True


def answers(found: dict) -> dict:
    """A lead form's answers as `receive` takes them. What does not fit goes into the message,
    because the academy paid for this lead."""
    given = {
        str(f.get("name", "")): ", ".join(str(v) for v in f.get("values") or [])
        for f in found.get("field_data") or []
    }
    name = given.pop("full_name", "")
    first, last = given.pop("first_name", ""), given.pop("last_name", "")
    data = {"name": name or f"{first} {last}".strip()}
    phone, email = given.pop("phone_number", ""), given.pop("email", "")
    if key_of(phone) and len(phone) <= 20:
        data["phone"] = phone
    elif phone:
        given["phone_number"] = phone
    try:
        validate_email(email)
        data["email"] = email
    except ValidationError:
        if email:
            given["email"] = email
    data["course"] = (given.pop("course", "") or given.pop("course_name", ""))[:150]
    lines = [f"{k.replace('_', ' ').strip().capitalize()}: {v}" for k, v in given.items()]
    if campaign := found.get("campaign_name"):
        lines.append(f"Campaign: {campaign}")
    data["message"] = "\n".join(lines)[:MAX_NOTE]
    data["name"] = (data["name"] or phone or email or "Facebook lead")[:150]
    data["source"] = Source.INSTAGRAM if found.get("platform") == "ig" else Source.FACEBOOK
    return data
