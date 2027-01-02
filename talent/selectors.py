"""Reading what `talent.services` writes."""

from datetime import timedelta

from django.db.models import (
    Avg,
    Count,
    Exists,
    F,
    IntegerField,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
)
from django.db.models.functions import Coalesce
from django.utils import timezone

from hr.models import Employee
from hr.rules import today
from rbac.models import Membership
from rbac.selectors import role_permissions
from talent.models import (
    Asset,
    Candidate,
    Feedback,
    Goal,
    Interview,
    Notice,
    NoticeFile,
    NoticeRead,
    Resume,
    Review,
    ReviewRound,
    Trainee,
    Training,
    Vacancy,
)

WHO = "employee__membership__user"


def _count(rows, owner: str) -> Coalesce:
    """How many of these belong to each row, in the same query."""
    found = rows.filter(**{owner: OuterRef("pk")}).order_by().values(owner)
    found = found.annotate(n=Count("pk")).values("n")
    return Coalesce(Subquery(found, output_field=IntegerField()), 0)


def vacancies() -> QuerySet[Vacancy]:
    return Vacancy.objects.select_related("department").annotate(
        people=_count(Candidate.objects.all(), "vacancy"),
        hired=_count(Candidate.objects.filter(stage="hired"), "vacancy"),
    )


def candidates() -> QuerySet[Candidate]:
    return Candidate.objects.select_related("vacancy", "employee").annotate(
        score=Subquery(
            Interview.objects.filter(candidate=OuterRef("pk"), score__isnull=False)
            .order_by()
            .values("candidate")
            .annotate(v=Avg("score"))
            .values("v")
        )
    )


def interviews() -> QuerySet[Interview]:
    return Interview.objects.select_related(
        "candidate__vacancy", "interviewer__membership__user", "academy"
    )


def may_see_resume(member: Membership, file: Resume) -> bool:
    if "recruitment.manage" in role_permissions(member.role):
        return True
    return Interview.objects.filter(
        candidate=file.candidate_id, interviewer__membership=member
    ).exists()


def rounds() -> QuerySet[ReviewRound]:
    return ReviewRound.objects.annotate(
        people=_count(Review.objects.all(), "round"),
        done=_count(Review.objects.filter(status="done"), "round"),
    )


def reviews() -> QuerySet[Review]:
    return Review.objects.select_related(
        "round", WHO, "employee__department", "reviewer__membership__user"
    )


def review_states() -> dict[str, Q]:
    return {
        "own_part": Q(status="self"),
        "manager": Q(status="manager"),
        "done": Q(status="done"),
        "advice": ~Q(advice=""),
    }


def team_of(me: Employee) -> Q:
    """Those who report to someone, or are in the department they are the head of."""
    return Q(manager=me) | Q(department__head=me)


def goals() -> QuerySet[Goal]:
    return Goal.objects.select_related(WHO)


def goal_states(academy) -> dict[str, Q]:
    reached = Q(reached__gte=F("target"))
    return {
        "open": ~reached & Q(due_on__gte=today(academy)),
        "achieved": reached,
        "missed": ~reached & Q(due_on__lt=today(academy)),
    }


def trainings() -> QuerySet[Training]:
    return Training.objects.annotate(
        people_count=_count(Trainee.objects.all(), "training"),
        completed=_count(Trainee.objects.filter(status="completed"), "training"),
    )


def training_states(academy) -> dict[str, Q]:
    now = today(academy)
    return {
        "upcoming": Q(first__gt=now),
        "now": Q(first__lte=now, last__gte=now),
        "over": Q(last__lt=now),
    }


def trainees() -> QuerySet[Trainee]:
    return Trainee.objects.select_related("training", WHO, "academy")


def assets() -> QuerySet[Asset]:
    return Asset.objects.select_related("holder__membership__user")


def asset_states() -> dict[str, Q]:
    return {name: Q(status=name) for name in ("free", "lent", "damaged", "gone")}


def notices() -> QuerySet[Notice]:
    read = NoticeRead.objects.all()
    return (
        Notice.objects.select_related("department", "by_user")
        .prefetch_related("files__academy")
        .annotate(
            read=_count(read, "notice"), agreed=_count(read.exclude(agreed_at=None), "notice")
        )
    )


def notices_for(me: Employee) -> QuerySet[Notice]:
    """Those for everyone and for one's own department. News from before someone joined is not
    shown, but policies are."""
    read = NoticeRead.objects.filter(notice=OuterRef("pk"), employee=me)
    return (
        Notice.objects.filter(Q(department=None) | Q(department=me.department_id))
        .filter(Q(kind="policy") | Q(created_at__date__gte=me.joined_on))
        .select_related("department", "by_user")
        .prefetch_related("files__academy")
        .annotate(is_read=Exists(read), agreed_at=Subquery(read.values("agreed_at")[:1]))
    )


def my_notice_states() -> dict[str, Q]:
    return {
        "unread": Q(is_read=False),
        "to_agree": Q(must_agree=True, agreed_at=None),
        "policies": Q(kind="policy"),
    }


def may_see_notice(member: Membership, file: NoticeFile) -> bool:
    if "hr_notice.manage" in role_permissions(member.role):
        return True
    me = Employee.objects.filter(membership=member).first()
    return bool(me) and notices_for(me).filter(pk=file.notice_id).exists()


def feedback() -> QuerySet[Feedback]:
    return Feedback.objects.select_related(WHO)


def feedback_states() -> dict[str, Q]:
    return {"open": Q(closed_at=None), "closed": Q(closed_at__isnull=False)}


def coming_interviews(me: Employee) -> int:
    since = timezone.now() - timedelta(hours=1)
    return Interview.objects.filter(interviewer=me, score=None, at__gte=since).count()
