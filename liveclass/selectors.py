from django.db.models import Q

from liveclass.models import LiveClassEvent, LiveClassParticipant


def participants(live_class):
    """Everyone who was in the class, teachers too."""
    return LiveClassParticipant.objects.filter(live_class=live_class).select_related(
        "membership__user", "removed_by"
    )


def chat(live_class, before=None):
    """Chat messages, newest first. `before` is the id of a message already shown."""
    rows = (
        LiveClassEvent.objects.filter(live_class=live_class, type=LiveClassEvent.Type.CHAT)
        .select_related("participant__membership__user")
        .order_by("-occurred_at", "-id")
    )
    if before:
        seen = rows.filter(public_id=before).values_list("occurred_at", "pk").first()
        if seen is None:  # not saved yet: everything that is saved is older, or nearly
            return rows
        rows = rows.filter(Q(occurred_at__lt=seen[0]) | Q(occurred_at=seen[0], pk__lt=seen[1]))
    return rows


def recordings(live_class):
    return live_class.recordings.select_related("started_by", "material")


def removed_from(membership, live_classes) -> set[int]:
    """Which of these classes this person was put out of."""
    return set(
        LiveClassParticipant.objects.filter(
            membership=membership, live_class__in=live_classes, removed_at__isnull=False
        ).values_list("live_class_id", flat=True)
    )
