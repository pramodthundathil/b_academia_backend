from liveclass.models import LiveClassParticipant


def participants(live_class):
    """Everyone who was in the class, teachers too."""
    return LiveClassParticipant.objects.filter(live_class=live_class).select_related(
        "membership__user", "removed_by"
    )


def recordings(live_class):
    return live_class.recordings.select_related("started_by", "material")


def removed_from(membership, live_classes) -> set[int]:
    """Which of these classes this person was put out of."""
    return set(
        LiveClassParticipant.objects.filter(
            membership=membership, live_class__in=live_classes, removed_at__isnull=False
        ).values_list("live_class_id", flat=True)
    )
