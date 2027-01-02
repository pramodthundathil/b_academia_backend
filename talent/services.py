"""Hiring, reviews, training, what people are lent, notices and feedback."""

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from common import audit
from common.exceptions import BusinessError
from courses import files
from hr import people
from hr.approvals import active
from hr.models import Employee
from hr.rules import hold, not_own, tell_employee, tell_hr, today
from notifications.models import Notification
from notifications.services import tell
from rbac.models import Membership, Role
from talent.models import (
    Asset,
    AssetMove,
    Candidate,
    Criterion,
    Feedback,
    Interview,
    Notice,
    NoticeFile,
    NoticeRead,
    Resume,
    Review,
    ReviewRound,
    ReviewScore,
    Trainee,
    Training,
)

MOST_FILES = 5
STAGE = Candidate.Stage


def _log(action: str, item, actor: Membership, **more) -> None:
    audit.record(action, item, actor=actor.user, academy=item.academy, **more)


def working(academy):
    """Everyone who works here today."""
    now = today(academy)
    return Employee.objects.filter(
        Q(left_on=None) | Q(left_on__gte=now), joined_on__lte=now
    ).select_related("membership__user", "membership__role")


# --- hiring ---------------------------
@transaction.atomic
def add_candidate(*, actor: Membership, resume=None, **data) -> Candidate:
    vacancy = data["vacancy"]
    if not vacancy.is_open:
        raise BusinessError("This vacancy is closed.")
    found = Candidate.objects.create(academy=vacancy.academy, **data)
    if resume:
        add_resume(found, resume)
    _log("candidate.added", found, actor)
    return found


def add_resume(candidate: Candidate, upload) -> Resume:
    return files.attach(Resume, upload, owner={"candidate": candidate}, most=MOST_FILES)


def _candidate(candidate: Candidate) -> Candidate:
    Candidate.objects.select_for_update().get(pk=candidate.pk)
    found = Candidate.objects.select_related("vacancy__department", "academy").get(pk=candidate.pk)
    if found.stage == STAGE.HIRED:
        raise BusinessError("They are an employee already.")
    return found


@transaction.atomic
def move(candidate: Candidate, *, actor: Membership, stage: str) -> Candidate:
    found = _candidate(candidate)
    if stage == STAGE.HIRED:
        raise BusinessError("Use Hire, which also makes the employee.")
    before = audit.snapshot(found, ["stage"])
    found.stage = stage
    found.save()
    audit.record_update("candidate.moved", found, before, actor=actor.user, academy=found.academy)
    return found


@transaction.atomic
def hire(
    candidate: Candidate, *, actor: Membership, joined_on: date, role: Role | None = None, **more
) -> Employee:
    """Make the chosen candidate an employee, with what is known about them already."""
    found = _candidate(candidate)
    if found.stage != STAGE.SELECTED:
        raise BusinessError("Select the candidate first.")
    employee = people.add_employee(
        found.academy, actor=actor, role=role, joined_on=joined_on, full_name=found.name,
        email=found.email, phone=found.phone,
        **{
            "department": found.vacancy.department, "job_title": found.vacancy.title[:80],
            "type": found.vacancy.type, **more,
        },
    )  # fmt: skip
    found.stage, found.employee = STAGE.HIRED, employee
    found.save()
    _log("candidate.hired", found, actor, after={"employee": str(employee)})
    return employee


def _when(at: datetime, academy) -> str:
    return f"{timezone.localtime(at, ZoneInfo(academy.timezone)):%-d %b %Y, %-I:%M %p}"


@transaction.atomic
def plan_interview(
    candidate: Candidate, *, actor: Membership, interviewer: Employee, at: datetime, place: str = ""
) -> Interview:
    found = _candidate(candidate)
    if found.stage == STAGE.REJECTED:
        raise BusinessError("This candidate was rejected.")
    if interviewer.left_on:
        raise BusinessError("The interviewer has left.")
    interview = Interview.objects.create(
        academy=found.academy, candidate=found, interviewer=interviewer, at=at, place=place
    )
    if found.stage in (STAGE.APPLIED, STAGE.SHORTLISTED):
        found.stage = STAGE.INTERVIEW
        found.save()
    _log("interview.planned", interview, actor, after={"candidate": found.name})
    tell_employee(
        interviewer, title=f"Interview: {found.name}", link="/my-hr/interviews",
        body=f"For {found.vacancy.title}, on {_when(at, found.academy)}. {place}".strip(),
    )  # fmt: skip
    return interview


@transaction.atomic
def drop_interview(interview: Interview, *, actor: Membership) -> None:
    if interview.score:
        raise BusinessError("This interview took place already.")
    _log("interview.dropped", interview, actor)
    tell_employee(
        interview.interviewer, title=f"Interview cancelled: {interview.candidate.name}",
        body=f"It was on {_when(interview.at, interview.academy)}.", link="/my-hr/interviews",
    )  # fmt: skip
    interview.delete()


@transaction.atomic
def score_interview(
    interview: Interview, *, actor: Membership, score: int, feedback: str = ""
) -> Interview:
    interview.score, interview.feedback = score, feedback
    interview.save()
    _log("interview.scored", interview, actor)
    tell_hr(
        interview.academy, "recruitment.manage",
        title=f"Interview result: {interview.candidate.name}",
        body=f"{interview.interviewer.name} gave {score} of 5.",
        link=f"/hr/recruitment/candidates/{interview.candidate.public_id}",
    )  # fmt: skip
    return interview


# --- reviews ---------------------------
@transaction.atomic
def start_round(academy, *, actor: Membership, name: str, first: date, last: date) -> ReviewRound:
    """A review for everyone who works here now, with the questions as they are now."""
    asked = list(Criterion.objects.filter(is_active=True))
    if not asked:
        raise BusinessError("Add what people are rated on first.")
    round = ReviewRound.objects.create(academy=academy, name=name, first=first, last=last)
    staff = list(working(academy).select_related("manager", "department__head"))
    reviews = []
    for e in staff:
        head = e.department.head if e.department else None
        boss = next(
            (b for b in (e.manager, head) if b and b.membership_id and not b.left_on and b != e),
            None,
        )
        can_sign_in = e.membership and e.membership.status == Membership.Status.ACTIVE
        reviews.append(
            Review(
                academy=academy, round=round, employee=e, reviewer=boss,
                status=Review.Status.SELF if can_sign_in else Review.Status.MANAGER,
            )
        )  # fmt: skip
    Review.objects.bulk_create(reviews)
    scores = []
    for review in reviews:
        member = review.employee.membership
        is_trainer = bool(member and member.role.base_type == Role.BaseType.TRAINER)
        scores += [
            ReviewScore(academy=academy, review=review, name=c.name, weight=c.weight)
            for c in asked
            if c.whom in ("", "trainer" if is_trainer else "staff")
        ]
    ReviewScore.objects.bulk_create(scores, batch_size=1000)
    members = [r.employee.membership for r in reviews if r.status == Review.Status.SELF]
    tell(
        members, academy_id=academy.pk, kind=Notification.Kind.HR, title=f"Your review: {name}",
        body="Rate your own work first. Your reviewer does their part after that.",
        link="/my-hr/reviews",
    )  # fmt: skip
    _log("review.round_started", round, actor, after={"people": len(reviews)})
    return round


def _review(review: Review) -> Review:
    Review.objects.select_for_update().get(pk=review.pk)
    found = Review.objects.select_related(
        "round", "academy", "employee__membership__user", "reviewer__membership__user"
    ).get(pk=review.pk)
    if not found.round.is_open:
        raise BusinessError("These reviews are closed.")
    return found


def _rate(review: Review, scores: dict, field: str) -> list[ReviewScore]:
    rows = list(review.scores.all())
    if {str(r.public_id) for r in rows} != set(scores):
        raise BusinessError("Give a rating for each line.")
    for row in rows:
        setattr(row, field, scores[str(row.public_id)])
    ReviewScore.objects.bulk_update(rows, [field])
    return rows


@transaction.atomic
def rate_self(review: Review, *, actor: Membership, scores: dict, own_words: str = "") -> Review:
    found = _review(review)
    if found.status != Review.Status.SELF:
        raise BusinessError("You have sent your part already.")
    _rate(found, scores, "own")
    found.own_words, found.status = own_words, Review.Status.MANAGER
    found.save()
    message = {
        "title": f"To review: {found.employee.name}",
        "body": f"{found.round.name}. They have done their own part.",
    }
    if found.reviewer:
        tell_employee(found.reviewer, link="/my-hr/reviews?tab=team", **message)
    else:
        tell_hr(found.academy, "performance.manage", link="/hr/performance", **message)
    return found


@transaction.atomic
def rate(
    review: Review, *, actor: Membership, scores: dict, feedback: str, advice: str = "",
    raise_percent: Decimal | None = None,
) -> Review:  # fmt: skip
    """The reviewer's part. It can be done without the person's own part, and changed while the
    round is open."""
    found = _review(review)
    if found.employee.membership_id == actor.pk:
        raise BusinessError("Someone else has to review you.")
    rows = _rate(found, scores, "given")
    total = sum(r.weight for r in rows)
    points = sum(r.given * r.weight for r in rows)
    found.rating = (Decimal(points) / total).quantize(Decimal("0.01")) if total else None
    found.feedback, found.advice = feedback, advice
    found.raise_percent = raise_percent if advice in ("raise", "promotion") else None
    found.status, found.done_at = Review.Status.DONE, timezone.now()
    found.save()
    _log("review.done", found, actor, after={"employee": str(found.employee)})
    tell_employee(
        found.employee, title=f"Your review is ready: {found.round.name}",
        body="Your reviewer has finished. You can read it now.", link="/my-hr/reviews",
    )  # fmt: skip
    if advice:
        tell_hr(
            found.academy, "performance.manage", link="/hr/performance?show=advice",
            title=f"{found.get_advice_display()} suggested for {found.employee.name}",
            body=f"{found.round.name}, rated {found.rating} of 5.",
        )  # fmt: skip
    return found


@transaction.atomic
def set_reviewer(review: Review, *, actor: Membership, reviewer: Employee) -> Review:
    found = _review(review)
    if found.status == Review.Status.DONE:
        raise BusinessError("This review is done.")
    if reviewer.pk == found.employee_id:
        raise BusinessError("Someone else has to review them.")
    if not reviewer.membership_id or reviewer.left_on:
        raise BusinessError("Choose someone who signs in.")
    found.reviewer = reviewer
    found.save()
    _log("review.reviewer_set", found, actor, after={"reviewer": reviewer.name})
    if found.status == Review.Status.MANAGER:
        tell_employee(
            reviewer, title=f"To review: {found.employee.name}", body=f"{found.round.name}.",
            link="/my-hr/reviews?tab=team",
        )  # fmt: skip
    return found


@transaction.atomic
def set_round(round: ReviewRound, *, actor: Membership, is_open: bool) -> ReviewRound:
    round.is_open = is_open
    round.save()
    _log("review.round_opened" if is_open else "review.round_closed", round, actor)
    return round


# --- training ---------------------------
@transaction.atomic
def add_trainees(training: Training, *, actor: Membership, employees: list[Employee]) -> int:
    have = set(training.people.values_list("employee_id", flat=True))
    new = [e for e in employees if e.pk not in have and not e.left_on]
    Trainee.objects.bulk_create(
        Trainee(academy=training.academy, training=training, employee=e) for e in new
    )
    if new:
        _log("training.people_added", training, actor, after={"people": len(new)})
    members = [e.membership_id for e in new if e.membership_id]
    days = f"{training.first:%-d %b %Y}"
    if training.last != training.first:
        days += f" to {training.last:%-d %b %Y}"
    tell(
        active().filter(pk__in=members), academy_id=training.academy_id,
        kind=Notification.Kind.HR, title=f"Training: {training.name}",
        body=f"{days}. {training.place}".strip(), link="/my-hr/trainings",
    )  # fmt: skip
    return len(new)


@transaction.atomic
def mark_trainee(trainee: Trainee, *, actor: Membership, status: str, score=None) -> Trainee:
    was = trainee.status
    trainee.status = status
    trainee.score = score if status in ("attended", "completed") else None
    trainee.save()
    _log("training.marked", trainee, actor, after={"status": status})
    if status == Trainee.Status.COMPLETED and was != status:
        tell_employee(
            trainee.employee, title=f"Training completed: {trainee.training.name}",
            body="Your completion certificate is ready.", link="/my-hr/trainings",
        )  # fmt: skip
    return trainee


# --- what people are lent ---------------------------
A = Asset.Status


def _asset(asset: Asset) -> Asset:
    Asset.objects.select_for_update().get(pk=asset.pk)
    return Asset.objects.select_related("holder__membership__user", "academy").get(pk=asset.pk)


def _moved(asset: Asset, what: str, *, actor, day: date, note: str, employee=None) -> Asset:
    if day > today(asset.academy):
        raise BusinessError("That day has not come yet.")
    asset.save()
    AssetMove.objects.create(
        academy=asset.academy, asset=asset, employee=employee, what=what, day=day, note=note,
        by_user=actor.user,
    )  # fmt: skip
    _log("asset.moved", asset, actor, reason=note, after={"what": what, "who": str(employee or "")})
    return asset


@transaction.atomic
def lend(asset: Asset, *, actor: Membership, employee: Employee, day: date, note: str = ""):
    found = _asset(asset)
    if found.status != A.FREE:
        raise BusinessError(f"{found.name} is not free.")
    employee = hold(employee)
    if employee.left_on and employee.left_on < today(found.academy):
        raise BusinessError("They have left.")
    found.status, found.holder = A.LENT, employee
    _moved(found, "Given", actor=actor, day=day, note=note, employee=employee)
    tell_employee(
        employee, email=False, title=f"Given to you: {found}", body=note, link="/my-hr/assets"
    )
    return found


@transaction.atomic
def take_back(
    asset: Asset, *, actor: Membership, day: date, status: str = A.FREE, note: str = ""
) -> Asset:
    """Also how one that was repaired is free again, or one is written off."""
    found = _asset(asset)
    if status == A.LENT or found.status == status:
        raise BusinessError("Choose what state it is in now.")
    what = {A.FREE: "Given back", A.DAMAGED: "Damaged", A.GONE: "Lost or thrown away"}[status]
    if found.status != A.LENT and status == A.FREE:
        what = "In use again"
    if status != A.FREE and not note:
        raise BusinessError("Say what happened to it.")
    who, found.holder, found.status = found.holder, None, status
    _moved(found, what, actor=actor, day=day, note=note, employee=who)
    if who:
        tell_employee(who, email=False, title=f"{what}: {found}", body=note, link="/my-hr/assets")
    return found


# --- notices and feedback ---------------------------
def readers(notice: Notice):
    rows = working(notice.academy)
    return rows.filter(department=notice.department_id) if notice.department_id else rows


@transaction.atomic
def publish(academy, *, actor: Membership, uploads=(), **data) -> Notice:
    notice = Notice.objects.create(academy=academy, by_user=actor.user, **data)
    for upload in uploads:
        files.attach(NoticeFile, upload, owner={"notice": notice}, most=MOST_FILES)
    _log("notice.published", notice, actor)
    members = readers(notice).exclude(membership=None).values("membership")
    body = "Please read it and say that you agree." if notice.must_agree else ""
    tell(
        active().filter(pk__in=members).exclude(pk=actor.pk), academy_id=academy.pk,
        kind=Notification.Kind.HR, title=f"{notice.get_kind_display()}: {notice.title}",
        body=body, link=f"/my-hr/notices/{notice.public_id}", button="Read",
    )  # fmt: skip
    return notice


def read(notice: Notice, employee: Employee, *, agree: bool = False) -> NoticeRead:
    """Opening it counts as reading. Agreeing is once and for all."""
    try:
        with transaction.atomic():
            row, _ = NoticeRead.objects.get_or_create(
                notice=notice, employee=employee, defaults={"academy": notice.academy}
            )
    except IntegrityError:
        row = NoticeRead.objects.get(notice=notice, employee=employee)
    if agree and not row.agreed_at:
        row.agreed_at = timezone.now()
        row.save()
    return row


@transaction.atomic
def send_feedback(
    employee: Employee, *, kind: str, body: str, is_anonymous: bool = False
) -> Feedback:
    """An anonymous one is not in the log either, and says nothing about who sent it."""
    found = Feedback.objects.create(
        academy=employee.academy, kind=kind, body=body, employee=None if is_anonymous else employee
    )
    tell_hr(
        employee.academy, "feedback.view", title=f"New {found.get_kind_display().lower()}",
        body="From someone who did not give their name." if is_anonymous else employee.name,
        link="/hr/feedback",
    )  # fmt: skip
    return found


@transaction.atomic
def answer(feedback: Feedback, *, actor: Membership, text: str, close: bool) -> Feedback:
    if feedback.employee:
        not_own(feedback.employee, actor, "feedback.view")
    feedback.answer, feedback.closed_at = text, timezone.now() if close else None
    feedback.save()
    _log("feedback.answered", feedback, actor)
    if feedback.employee and text:
        tell_employee(
            feedback.employee, title="Your message was answered", body=text, link="/my-hr/feedback"
        )
    return feedback
