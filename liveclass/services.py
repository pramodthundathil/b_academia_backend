from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone

from common import audit
from common.background import run_in_background
from common.exceptions import BusinessError
from enrollments.models import Enrollment
from live.models import LiveClass
from live.tasks import remove_from_native_room
from liveclass.models import LiveClassParticipant


def register(live_class: LiveClass, roles: dict[int, str]) -> set[int]:
    """Record who is in the room, by membership. Returns those who were put out before."""
    known = dict(
        LiveClassParticipant.objects.filter(
            live_class=live_class, membership_id__in=roles
        ).values_list("membership_id", "removed_at")
    )
    new = [
        LiveClassParticipant(
            academy_id=live_class.academy_id,
            live_class=live_class,
            membership_id=pk,
            role=role,
            video_allowed=role == LiveClassParticipant.Role.HOST,
        )
        for pk, role in roles.items()
        if pk not in known
    ]
    if new:  # two reports may arrive together
        LiveClassParticipant.objects.bulk_create(new, ignore_conflicts=True)
    return {pk for pk, removed_at in known.items() if removed_at}


def _student(live_class: LiveClass, member_id):
    enrollment = get_object_or_404(
        Enrollment.objects.select_related("student__user")
        .filter(course_id=live_class.course_id, student__public_id=member_id)
        .order_by("-id")[:1]
    )
    return enrollment.student


def _change(live_class: LiveClass, member_id, *, actor, remove: bool) -> LiveClassParticipant:
    student = _student(live_class, member_id)
    # The class first, as ending it does.
    lc = LiveClass.objects.select_for_update().get(pk=live_class.pk)
    if lc.status != LiveClass.Status.LIVE:
        raise BusinessError("This live class is not running.")
    if remove:  # they may have entered since the last report
        person, _ = LiveClassParticipant.objects.get_or_create(
            live_class=lc,
            membership=student,
            defaults={"academy_id": lc.academy_id, "role": LiveClassParticipant.Role.STUDENT},
        )
    else:
        person = get_object_or_404(LiveClassParticipant, live_class=lc, membership=student)
    if person.role != LiveClassParticipant.Role.STUDENT:
        raise BusinessError("Only students can be removed.")
    if bool(person.removed_at) == remove:
        return person
    person.removed_at, person.removed_by = (timezone.now(), actor) if remove else (None, None)
    person.save(update_fields=["removed_at", "removed_by", "updated_at"])
    audit.record(
        "live_class.student_removed" if remove else "live_class.student_let_back",
        lc,
        actor=actor,
        academy=live_class.academy,
        after={"student": student.user.full_name},
    )
    return person


@transaction.atomic
def remove_student(live_class: LiveClass, member_id, *, actor) -> LiveClassParticipant:
    """Put a student out of a running class. They get no new ticket until they are let back."""
    person = _change(live_class, member_id, actor=actor, remove=True)
    room, member = str(live_class.public_id), str(person.membership.public_id)
    transaction.on_commit(lambda: run_in_background(remove_from_native_room, room, member))
    return person


@transaction.atomic
def let_back(live_class: LiveClass, member_id, *, actor) -> LiveClassParticipant:
    return _change(live_class, member_id, actor=actor, remove=False)
