"""Hiring, reviews, goals, training, what people are lent, notices and feedback."""

from django.db import transaction
from django.db.models import OuterRef, Q, Subquery
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from api import talent_serializers as t
from api.permissions import ANY_MEMBER
from api.views.base import SummaryMixin
from api.views.hr import HrViewSet, Mine, SetUpViewSet
from common import audit
from common.exceptions import BusinessError
from courses import files
from hr.models import Employee
from hr.people import tell_employee
from rbac.models import Role
from talent import selectors, services
from talent.models import (
    Asset,
    Candidate,
    Criterion,
    Goal,
    NoticeRead,
    Training,
    Vacancy,
)

NAMES = ["employee__full_name", "employee__membership__user__full_name"]
UPLOADS = [MultiPartParser, FormParser, JSONParser]


def all_of(ids) -> list[Employee]:
    found = list(Employee.objects.filter(public_id__in=set(ids)))
    if len(found) != len(set(ids)):
        raise NotFound
    return found


class Managed(SetUpViewSet):
    """A list with its own permission instead of `hr.manage`."""

    permission = ""

    @property
    def required(self):
        return dict.fromkeys(
            ("list", "summary", "retrieve", "create", "partial_update", "destroy"), self.permission
        )


# --- hiring ---------------------------
class VacancyViewSet(SummaryMixin, Managed):
    model, serializer, permission = Vacancy, t.VacancySerializer, "recruitment.manage"
    search = ["title"]
    used = "People applied for this, so it cannot be deleted. Close it instead."

    def states(self):
        return {"open": Q(is_open=True), "closed": Q(is_open=False)}

    def get_queryset(self):
        return selectors.vacancies()

    def write(self, item):
        fields = ["title", "department", "type", "openings", "about", "closes_on", "is_open"]
        return audit.save_and_record(item, "vacancy", fields, actor=self.request.user)

    def destroy(self, request, public_id):
        if self.one().candidates.exists():  # deleting it would delete them too
            raise BusinessError(self.used)
        return super().destroy(request, public_id)


class CandidateViewSet(SummaryMixin, HrViewSet):
    required = {
        **dict.fromkeys(
            ("list", "summary", "retrieve", "create", "partial_update", "destroy", "move",
             "add_file", "remove_file"), "recruitment.manage",
        ),
        "hire": "recruitment.manage",
    }  # fmt: skip
    parser_classes = UPLOADS
    search = ["name", "email", "phone"]
    filters = {"vacancy": "vacancy__public_id"}
    sortable = {"name": "name", "applied": "created_at", "score": "score"}

    def states(self):
        return {stage: Q(stage=stage) for stage in Candidate.Stage.values}

    def get_queryset(self):
        return selectors.candidates()

    def rows_to_count(self):
        return Candidate.objects.all()

    def list(self, request):
        return self.many(self.get_queryset(), t.CandidateSerializer)

    def _full(self, candidate, status=200):
        found = self.get_queryset().prefetch_related("files__academy").get(pk=candidate.pk)
        rows = selectors.interviews().filter(candidate=found)[:20]
        data = {
            **t.CandidateSerializer(found).data,
            "files": t.link_list(found, self.request.membership),
            "interviews": t.InterviewSerializer(rows, many=True).data,
        }
        return Response(data, status=status)

    def retrieve(self, request, public_id):
        return self._full(self.one())

    def create(self, request):
        data = self.valid(t.CandidateInput)
        return self._full(services.add_candidate(actor=request.membership, **data), 201)

    @transaction.atomic
    def partial_update(self, request, public_id):
        item = self.one()
        data = self.valid(t.CandidateInput, partial=True)
        data.pop("resume", None)
        for key, value in data.items():
            setattr(item, key, value)
        fields = ["vacancy", "name", "email", "phone", "source", "note"]
        return self._full(audit.save_and_record(item, "candidate", fields, actor=request.user))

    def destroy(self, request, public_id):
        """With their files, as someone may ask an academy to forget them."""
        item = self.one()
        if item.stage == Candidate.Stage.HIRED:
            raise BusinessError("They are an employee now.")
        stored = list(item.files.select_related("academy"))
        with transaction.atomic():
            audit.record("candidate.deleted", item, actor=request.user, academy=request.academy)
            item.delete()
            transaction.on_commit(lambda: files.delete_files(stored))
        return Response(status=204)

    @action(detail=True, methods=["post"])
    def move(self, request, public_id):
        data = self.valid(t.StageInput)
        return self._full(services.move(self.one(), actor=request.membership, **data))

    @action(detail=True, methods=["post"])
    def hire(self, request, public_id):
        data = self.valid(t.HireInput)
        self.need("staff.create")
        role = data.get("role")
        if role and role.base_type == Role.BaseType.TRAINER:
            self.need("trainer.create")
        found = services.hire(self.one(), actor=request.membership, **data)
        return Response({"employee": str(found.public_id)}, status=201)

    @action(detail=True, methods=["post"], url_path="files")
    def add_file(self, request, public_id):
        item = self.one()
        services.add_resume(item, self.valid(t.FileInput)["file"])
        return self._full(item, 201)

    @action(detail=True, methods=["delete"], url_path="files/(?P<file_id>[0-9a-f-]{36})")
    def remove_file(self, request, public_id, file_id):
        item = self.one()
        stored = item.files.select_related("academy").filter(public_id=file_id).first()
        if stored is None:
            raise NotFound
        with transaction.atomic():
            stored.delete()
            transaction.on_commit(lambda: files.delete_files([stored]))
        return self._full(item)


class InterviewViewSet(HrViewSet):
    required = dict.fromkeys(("list", "create", "destroy"), "recruitment.manage")
    filters = {"candidate": "candidate__public_id"}
    search = ["candidate__name"]
    sortable = {"at": "at"}

    def states(self):
        return {"waiting": Q(score=None), "done": Q(score__isnull=False)}

    def get_queryset(self):
        return selectors.interviews()

    def list(self, request):
        return self.many(self.get_queryset(), t.InterviewSerializer)

    def create(self, request):
        data = self.valid(t.InterviewInput)
        found = services.plan_interview(data.pop("candidate"), actor=request.membership, **data)
        return self.out(t.InterviewSerializer, self.get_queryset().get(pk=found.pk), 201)

    def destroy(self, request, public_id):
        services.drop_interview(self.one(), actor=request.membership)
        return Response(status=204)


class MyInterviewViewSet(Mine, InterviewViewSet):
    required = {"list": ANY_MEMBER, "score": ANY_MEMBER}
    filters = {}
    search = []

    def get_queryset(self):
        rows = super().get_queryset().filter(interviewer=self.me)
        return rows.prefetch_related("candidate__files__academy")

    def list(self, request):
        return self.many(self.get_queryset(), t.MyInterviewSerializer)

    @action(detail=True, methods=["post"])
    def score(self, request, public_id):
        data = self.valid(t.InterviewScoreInput)
        found = services.score_interview(self.one(), actor=request.membership, **data)
        return self.out(t.MyInterviewSerializer, found)


# --- reviews and goals ---------------------------
class CriterionViewSet(Managed):
    model, serializer, permission = Criterion, t.CriterionSerializer, "performance.manage"


class RoundViewSet(HrViewSet):
    required = dict.fromkeys(("list", "create", "state", "destroy"), "performance.manage")
    search = ["name"]
    filters = {"id": "public_id"}

    def get_queryset(self):
        return selectors.rounds()

    def list(self, request):
        return self.many(self.get_queryset(), t.RoundSerializer)

    def _again(self, found, status=200):
        return self.out(t.RoundSerializer, self.get_queryset().get(pk=found.pk), status)

    def create(self, request):
        data = self.valid(t.RoundSerializer)
        return self._again(
            services.start_round(request.academy, actor=request.membership, **data), 201
        )

    @action(detail=True, methods=["post"])
    def state(self, request, public_id):
        data = self.valid(t.OpenInput)
        return self._again(services.set_round(self.one(), actor=request.membership, **data))

    def destroy(self, request, public_id):
        found = self.one()
        if found.reviews.exclude(status="self").exists():
            raise BusinessError("People have worked on these reviews. Close them instead.")
        with transaction.atomic():
            audit.record("review.round_deleted", found, actor=request.user, academy=request.academy)
            found.delete()
        return Response(status=204)


class ReviewViewSet(SummaryMixin, HrViewSet):
    required = dict.fromkeys(
        ("list", "summary", "retrieve", "reviewer", "rate"), "performance.manage"
    )
    search = NAMES
    filters = {"round": "round__public_id", "employee": "employee__public_id"}
    sortable = {"rating": "rating"}

    def states(self):
        return selectors.review_states()

    def get_queryset(self):
        return selectors.reviews()

    def list(self, request):
        return self.many(self.get_queryset(), t.ReviewRow)

    def _full(self, review):
        return self.out(t.ReviewSerializer, self.get_queryset().get(pk=review.pk))

    def retrieve(self, request, public_id):
        return self._full(self.one())

    @action(detail=True, methods=["post"])
    def reviewer(self, request, public_id):
        data = self.valid(t.ReviewerInput)
        return self._full(services.set_reviewer(self.one(), actor=request.membership, **data))

    @action(detail=True, methods=["post"])
    def rate(self, request, public_id):
        data = {"feedback": "", **self.valid(t.RateInput)}
        return self._full(services.rate(self.one(), actor=request.membership, **data))


class MyReviewViewSet(Mine, HrViewSet):
    required = {**Mine.required, "own": ANY_MEMBER}

    def get_queryset(self):
        return selectors.reviews().filter(employee=self.me)

    def list(self, request):
        return self.many(self.get_queryset(), t.OwnReviewRow)

    def retrieve(self, request, public_id):
        return self.out(t.OwnReviewSerializer, self.one())

    @action(detail=True, methods=["post"])
    def own(self, request, public_id):
        """My part of my own review."""
        data = self.valid(t.SelfInput)
        services.rate_self(self.one(), actor=request.membership, **data)
        return self.out(t.OwnReviewSerializer, self.one())


class TeamReviewViewSet(Mine, ReviewViewSet):
    """The reviews I have to write."""

    required = dict.fromkeys(("list", "summary", "retrieve", "rate"), ANY_MEMBER)
    filters = {}
    search = NAMES

    def get_queryset(self):
        return super().get_queryset().filter(reviewer=self.me)


class GoalViewSet(SummaryMixin, HrViewSet):
    required = dict.fromkeys(
        ("list", "summary", "create", "partial_update", "destroy"), "performance.manage"
    )
    search = [*NAMES, "name"]
    filters = {"employee": "employee__public_id"}
    sortable = {"due": "due_on"}

    def states(self):
        return selectors.goal_states(self.request.academy)

    def get_queryset(self):
        return selectors.goals()

    def list(self, request):
        return self.many(self.get_queryset(), t.GoalSerializer)

    def may_set(self, employee) -> bool:
        return True

    def _save(self, item):
        fields = ["employee", "name", "target", "reached", "unit", "due_on"]
        return audit.save_and_record(item, "goal", fields, actor=self.request.user)

    @transaction.atomic
    def create(self, request):
        data = self.valid(t.GoalSerializer)
        if not self.may_set(data["employee"]):
            raise NotFound
        item = self._save(Goal(academy=request.academy, **data))
        if item.employee.membership_id != request.membership.pk:
            tell_employee(
                item.employee, email=False, title=f"New goal: {item.name}",
                body=f"By {item.due_on:%-d %b %Y}.", link="/my-hr/goals",
            )  # fmt: skip
        return self.out(t.GoalSerializer, item, 201)

    @transaction.atomic
    def partial_update(self, request, public_id):
        item = self.one()
        data = self.valid(t.GoalSerializer, instance=item, partial=True)
        data.pop("employee", None)
        for key, value in data.items():
            setattr(item, key, value)
        return self.out(t.GoalSerializer, self._save(item))

    @transaction.atomic
    def destroy(self, request, public_id):
        item = self.one()
        audit.record("goal.deleted", item, actor=request.user, academy=request.academy)
        item.delete()
        return Response(status=204)


class TeamGoalViewSet(Mine, GoalViewSet):
    """The goals of my team, which I set."""

    required = dict.fromkeys(
        ("list", "summary", "create", "partial_update", "destroy", "team"), ANY_MEMBER
    )
    filters = {}
    search = [*NAMES, "name"]

    def get_queryset(self):
        mine = Employee.objects.filter(selectors.team_of(self.me)).exclude(pk=self.me.pk)
        return super().get_queryset().filter(employee__in=mine.values("pk"))

    def may_set(self, employee) -> bool:
        mine = Employee.objects.filter(selectors.team_of(self.me), pk=employee.pk)
        return employee.pk != self.me.pk and mine.exists()

    @action(detail=False, methods=["get"])
    def team(self, request):
        """Who I can set goals for."""
        rows = (
            Employee.objects.filter(selectors.team_of(self.me), left_on=None)
            .exclude(pk=self.me.pk)
            .select_related("membership__user")
            .distinct()
        )
        page = self.paginate_queryset(rows)
        return self.get_paginated_response([{"id": str(e.public_id), "name": e.name} for e in page])


class MyGoalViewSet(Mine, HrViewSet):
    required = {"list": ANY_MEMBER, "reached": ANY_MEMBER}

    def get_queryset(self):
        return selectors.goals().filter(employee=self.me)

    def list(self, request):
        return self.many(self.get_queryset(), t.GoalSerializer)

    @action(detail=True, methods=["post"])
    def reached(self, request, public_id):
        item = self.one()
        item.reached = self.valid(t.ReachedInput)["reached"]
        found = audit.save_and_record(item, "goal", ["reached"], actor=request.user)
        return self.out(t.GoalSerializer, found)


# --- training ---------------------------
class TrainingViewSet(SummaryMixin, Managed):
    model, serializer, permission = Training, t.TrainingSerializer, "training.manage"
    search = ["name", "given_by"]
    sortable = {"first": "first", "name": "name"}

    @property
    def required(self):
        return {**super().required, "people": "training.manage"}

    def states(self):
        return selectors.training_states(self.request.academy)

    def get_queryset(self):
        return selectors.trainings()

    def write(self, item):
        fields = ["name", "about", "given_by", "place", "first", "last"]
        return audit.save_and_record(item, "training", fields, actor=self.request.user)

    def retrieve(self, request, public_id):
        return self.out(self.serializer, self.one())

    def destroy(self, request, public_id):
        if self.one().people.filter(status__in=["attended", "completed"]).exists():
            raise BusinessError("People took part in this, so it stays on their record.")
        return super().destroy(request, public_id)

    @action(detail=True, methods=["post"])
    def people(self, request, public_id):
        staff = all_of(self.valid(t.PeopleInput)["employees"])
        n = services.add_trainees(self.one(), actor=request.membership, employees=staff)
        return Response({"added": n}, status=201)


class TraineeViewSet(HrViewSet):
    required = dict.fromkeys(("list", "partial_update", "destroy"), "training.manage")
    search = NAMES
    filters = {"training": "training__public_id", "employee": "employee__public_id"}

    def get_queryset(self):
        return selectors.trainees()

    def list(self, request):
        return self.many(self.get_queryset(), t.TraineeSerializer)

    def partial_update(self, request, public_id):
        data = self.valid(t.TraineeInput)
        found = services.mark_trainee(self.one(), actor=request.membership, **data)
        return self.out(t.TraineeSerializer, found)

    def destroy(self, request, public_id):
        self.one().delete()
        return Response(status=204)


class MyTrainingViewSet(Mine, TraineeViewSet):
    required = {"list": ANY_MEMBER, "retrieve": ANY_MEMBER}
    filters = {}
    search = []

    def get_queryset(self):
        return super().get_queryset().filter(employee=self.me).order_by("-training__first", "-id")

    def retrieve(self, request, public_id):
        """For the certificate, which only a completed training has."""
        found = self.one()
        if found.status != "completed":
            raise NotFound
        return self.out(t.TraineeSerializer, found)


# --- what people are lent ---------------------------
class AssetViewSet(SummaryMixin, Managed):
    model, serializer, permission = Asset, t.AssetSerializer, "asset.manage"
    search = ["name", "tag", "holder__full_name", "holder__membership__user__full_name"]
    filters = {"id": "public_id", "holder": "holder__public_id", "kind": "kind"}
    sortable = {"name": "name"}

    @property
    def required(self):
        more = dict.fromkeys(("lend", "take_back", "moves"), self.permission)
        return {**super().required, **more}

    def states(self):
        return selectors.asset_states()

    def get_queryset(self):
        return selectors.assets()

    def write(self, item):
        fields = ["name", "kind", "tag", "value", "note"]
        return audit.save_and_record(item, "asset", fields, actor=self.request.user)

    def destroy(self, request, public_id):
        if self.one().moves.exists():
            raise BusinessError("This has a history. Mark it as gone instead.")
        return super().destroy(request, public_id)

    @action(detail=True, methods=["post"])
    def lend(self, request, public_id):
        found = services.lend(self.one(), actor=request.membership, **self.valid(t.LendInput))
        return self.out(self.serializer, found)

    @action(detail=True, methods=["post"], url_path="take-back")
    def take_back(self, request, public_id):
        found = services.take_back(self.one(), actor=request.membership, **self.valid(t.BackInput))
        return self.out(self.serializer, found)

    @action(detail=True, methods=["get"])
    def moves(self, request, public_id):
        rows = self.one().moves.select_related("employee__membership__user", "by_user")
        return self.paginated(rows, t.MoveSerializer)


class MyAssetViewSet(Mine, HrViewSet):
    required = {"list": ANY_MEMBER}

    def list(self, request):
        return self.many(Asset.objects.filter(holder=self.me), t.MyAssetSerializer)


# --- notices and feedback ---------------------------
class NoticeViewSet(HrViewSet):
    required = dict.fromkeys(
        ("list", "retrieve", "create", "destroy", "readers"), "hr_notice.manage"
    )
    parser_classes = UPLOADS
    search = ["title"]
    filters = {"kind": "kind"}

    def get_queryset(self):
        return selectors.notices()

    def list(self, request):
        return self.many(self.get_queryset(), t.NoticeRow)

    def retrieve(self, request, public_id):
        return self.out(t.NoticeSerializer, self.one())

    def create(self, request):
        data = self.valid(t.NoticeInput)
        uploads = data.pop("files", ())
        found = services.publish(request.academy, actor=request.membership, uploads=uploads, **data)
        return self.out(t.NoticeSerializer, self.get_queryset().get(pk=found.pk), 201)

    def destroy(self, request, public_id):
        item = self.one()
        stored = list(item.files.select_related("academy"))
        with transaction.atomic():
            audit.record("notice.deleted", item, actor=request.user, academy=request.academy)
            item.delete()
            transaction.on_commit(lambda: files.delete_files(stored))
        return Response(status=204)

    @action(detail=True, methods=["get"])
    def readers(self, request, public_id):
        """?show=missing for those who have not read it, or not agreed when they must."""
        notice = self.one()
        read = NoticeRead.objects.filter(notice=notice, employee=OuterRef("pk"))
        rows = services.readers(notice).annotate(
            read_at=Subquery(read.values("created_at")[:1]),
            agreed_at=Subquery(read.values("agreed_at")[:1]),
        )
        if request.query_params.get("show") == "missing":
            rows = rows.filter(agreed_at=None) if notice.must_agree else rows.filter(read_at=None)
        return self.paginated(rows, t.ReaderSerializer)


class MyNoticeViewSet(Mine, SummaryMixin, HrViewSet):
    required = {**Mine.required, "agree": ANY_MEMBER}
    search = ["title"]

    def states(self):
        return selectors.my_notice_states()

    def get_queryset(self):
        return selectors.notices_for(self.me)

    def list(self, request):
        return self.many(self.get_queryset(), t.MyNoticeRow)

    def retrieve(self, request, public_id):
        """Opening it marks it as read."""
        found = self.one()
        services.read(found, self.me)
        return self.out(t.MyNoticeSerializer, self.one())

    @action(detail=True, methods=["post"])
    def agree(self, request, public_id):
        found = self.one()
        if not found.must_agree:
            raise ValidationError({"detail": ["This only has to be read."]})
        services.read(found, self.me, agree=True)
        return self.out(t.MyNoticeSerializer, self.one())


class FeedbackViewSet(SummaryMixin, HrViewSet):
    required = dict.fromkeys(("list", "summary", "answer"), "feedback.view")
    search = ["body"]
    filters = {"kind": "kind"}

    def states(self):
        return selectors.feedback_states()

    def get_queryset(self):
        return selectors.feedback()

    def list(self, request):
        return self.many(self.get_queryset(), t.FeedbackSerializer)

    @action(detail=True, methods=["post"])
    def answer(self, request, public_id):
        data = self.valid(t.AnswerInput)
        found = services.answer(
            self.one(), actor=request.membership, text=data.get("answer", ""), close=data["close"]
        )
        return self.out(t.FeedbackSerializer, found)


class MyFeedbackViewSet(Mine, HrViewSet):
    required = {"list": ANY_MEMBER, "create": ANY_MEMBER}

    def list(self, request):
        rows = selectors.feedback().filter(employee=self.me)
        return self.many(rows, t.FeedbackSerializer)

    def create(self, request):
        found = services.send_feedback(self.me, **self.valid(t.FeedbackInput))
        return self.out(t.FeedbackSerializer, found, 201)
