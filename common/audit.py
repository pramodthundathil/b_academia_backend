from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Model

from common.context import request_meta
from common.models import AuditLog

_encoder = DjangoJSONEncoder()


def _jsonable(value):
    if isinstance(value, Model):
        return str(value)
    if value is None or isinstance(value, (bool, int, float, str, list, dict)):
        return value
    try:
        return _encoder.default(value)
    except TypeError:
        return str(value)


def snapshot(obj: Model, fields: list[str]) -> dict:
    return {f: _jsonable(getattr(obj, f)) for f in fields}


def record(
    action: str,
    obj: Model,
    *,
    actor=None,
    academy=None,
    before: dict | None = None,
    after: dict | None = None,
    reason: str = "",
) -> AuditLog:
    """Write one audit entry. `before`/`after` are reduced to the fields that changed."""
    before, after = before or {}, after or {}
    if before and after:
        changed = [k for k in after if before.get(k) != after[k]]
        before = {k: before.get(k) for k in changed}
        after = {k: after[k] for k in changed}
    meta = request_meta()
    return AuditLog.objects.create(
        action=action,
        academy=academy,
        actor=actor,
        object_type=obj._meta.label_lower,
        object_id=str(getattr(obj, "public_id", obj.pk)),
        object_label=str(obj)[:255],
        before={k: _jsonable(v) for k, v in before.items()},
        after={k: _jsonable(v) for k, v in after.items()},
        reason=reason,
        ip=meta.get("ip"),
        user_agent=meta.get("user_agent", "")[:255],
    )


def record_update(action: str, obj: Model, before: dict, *, actor, academy) -> None:
    """Log what changed since `before`, a snapshot. Saving without a change is not logged."""
    after = snapshot(obj, list(before))
    if after != before:
        record(action, obj, actor=actor, academy=academy, before=before, after=after)


def save_and_record(obj: Model, prefix: str, fields: list[str], *, actor) -> Model:
    """Save a form-bound object and log what changed, as `<prefix>.created` or `.updated`."""
    is_new = obj.pk is None
    before = {} if is_new else snapshot(type(obj)._default_manager.get(pk=obj.pk), fields)
    obj.save()
    obj.refresh_from_db()  # so "5" and "5.00" do not look like a change
    record(
        f"{prefix}.{'created' if is_new else 'updated'}",
        obj,
        actor=actor,
        before=before,
        after=snapshot(obj, fields),
    )
    return obj
