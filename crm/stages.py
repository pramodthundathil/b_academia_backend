"""The steps of an academy's pipeline. New academies get the defaults from `tenants.services`."""

from django.db import transaction
from django.db.models import Max

from common import audit
from common.exceptions import BusinessError
from crm.models import Stage
from tenants.models import Academy

DEFAULTS = [
    ("New", "open"),
    ("Contacted", "open"),
    ("Interested", "open"),
    ("Visit or demo", "open"),
    ("Joined", "won"),
    ("Lost", "lost"),
]


def seed_stages(academy) -> None:
    Stage.objects.bulk_create(
        [
            Stage(academy=academy, name=name, kind=kind, order=n)
            for n, (name, kind) in enumerate(DEFAULTS, start=1)
        ]
    )


def first_stage() -> Stage:
    return Stage.objects.filter(kind=Stage.Kind.OPEN).earliest("order", "id")


def _lock(academy) -> None:
    """Changes to the order of one academy's stages happen one at a time."""
    Academy.objects.select_for_update().get(pk=academy.pk)


def _check_name(name: str, stage: Stage | None = None) -> None:
    if Stage.objects.filter(name__iexact=name).exclude(pk=stage and stage.pk).exists():
        raise BusinessError("You already have a stage with this name.")


@transaction.atomic
def add_stage(academy, *, actor, name: str) -> Stage:
    """New stages go after the last open one. Won and Lost stay at the end."""
    _lock(academy)
    _check_name(name)
    last = Stage.objects.filter(kind=Stage.Kind.OPEN).aggregate(n=Max("order"))["n"] or 0
    for later in Stage.objects.filter(order__gt=last):
        later.order += 1
        later.save(update_fields=["order", "updated_at"])
    stage = Stage.objects.create(academy=academy, name=name, order=last + 1)
    audit.record("crm_stage.created", stage, actor=actor, academy=academy)
    return stage


@transaction.atomic
def rename_stage(stage: Stage, *, actor, name: str) -> Stage:
    _check_name(name, stage)
    before = audit.snapshot(stage, ["name"])
    stage.name = name
    stage.save(update_fields=["name", "updated_at"])
    audit.record_update("crm_stage.updated", stage, before, actor=actor, academy=stage.academy)
    return stage


@transaction.atomic
def move_stage(stage: Stage, *, up: bool) -> None:
    _lock(stage.academy)
    stage.refresh_from_db()
    if stage.kind != Stage.Kind.OPEN:
        raise BusinessError("This stage always comes last.")
    others = Stage.objects.filter(kind=Stage.Kind.OPEN)
    other = (
        others.filter(order__lt=stage.order).order_by("-order").first()
        if up
        else others.filter(order__gt=stage.order).order_by("order").first()
    )
    if other:
        stage.order, other.order = other.order, stage.order
        stage.save(update_fields=["order", "updated_at"])
        other.save(update_fields=["order", "updated_at"])


@transaction.atomic
def delete_stage(stage: Stage, *, actor) -> None:
    _lock(stage.academy)
    if stage.kind != Stage.Kind.OPEN:
        raise BusinessError("Every pipeline needs this stage. You can rename it.")
    if stage.leads.exists():
        raise BusinessError("There are leads in this stage. Move them first.")
    if Stage.objects.filter(kind=Stage.Kind.OPEN).count() == 1:
        raise BusinessError("A pipeline needs at least one open stage.")
    audit.record("crm_stage.deleted", stage, actor=actor, academy=stage.academy)
    stage.delete()
