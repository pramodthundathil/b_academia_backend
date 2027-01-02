from decimal import Decimal

from rest_framework import serializers

from api.serializers import IdMixin, RichTextField, TenantField
from courses import files
from hr.models import Department, Employee
from rbac.models import Role
from talent.models import (
    Asset,
    AssetMove,
    Candidate,
    Criterion,
    Feedback,
    Goal,
    Interview,
    Notice,
    Review,
    ReviewRound,
    ReviewScore,
    Trainee,
    Training,
    Vacancy,
)


def text(most: int, **kwargs) -> serializers.CharField:
    return serializers.CharField(
        max_length=most, **{"required": False, "allow_blank": True, **kwargs}
    )


def link_list(obj, membership) -> list[dict]:
    return [
        {
            "id": str(x.public_id), "file_name": x.file_name, "size": x.size,
            "link": files.link_for(x, membership),
        }
        for x in obj.files.all()
    ]  # fmt: skip


class Ordered(serializers.Serializer):
    """First and last day, in that order."""

    def validate(self, data):
        first = data.get("first", self.instance and self.instance.first)
        last = data.get("last", self.instance and self.instance.last)
        if first and last and last < first:
            raise serializers.ValidationError({"last": "This is before the first day."})
        return data


# --- hiring ---------------------------
class VacancySerializer(IdMixin, serializers.ModelSerializer):
    department = TenantField(Department, required=False, allow_null=True)
    department_name = serializers.CharField(source="department.name", read_only=True, default="")
    type_label = serializers.CharField(source="get_type_display", read_only=True)
    people = serializers.IntegerField(read_only=True, default=0)
    hired = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Vacancy
        fields = [
            "id", "title", "department", "department_name", "type", "type_label", "openings",
            "about", "closes_on", "is_open", "people", "hired",
        ]  # fmt: skip


class CandidateSerializer(IdMixin, serializers.ModelSerializer):
    vacancy_id = serializers.UUIDField(source="vacancy.public_id")
    vacancy = serializers.CharField(source="vacancy.title")
    stage_label = serializers.CharField(source="get_stage_display")
    score = serializers.FloatField(default=None)
    employee_id = serializers.UUIDField(source="employee.public_id", default=None)

    class Meta:
        model = Candidate
        fields = [
            "id", "vacancy_id", "vacancy", "name", "email", "phone", "source", "note", "stage",
            "stage_label", "score", "employee_id", "created_at",
        ]  # fmt: skip


class CandidateInput(serializers.ModelSerializer):
    vacancy = TenantField(Vacancy)
    resume = serializers.FileField(required=False)

    class Meta:
        model = Candidate
        fields = ["vacancy", "name", "email", "phone", "source", "note", "resume"]


class FileInput(serializers.Serializer):
    file = serializers.FileField()


class StageInput(serializers.Serializer):
    stage = serializers.ChoiceField(Candidate.Stage.choices)


class HireInput(serializers.Serializer):
    joined_on = serializers.DateField()
    role = TenantField(Role, required=False, allow_null=True)
    probation_ends_on = serializers.DateField(required=False, allow_null=True)


class InterviewSerializer(IdMixin, serializers.ModelSerializer):
    candidate_id = serializers.UUIDField(source="candidate.public_id")
    candidate = serializers.CharField(source="candidate.name")
    vacancy = serializers.CharField(source="candidate.vacancy.title")
    interviewer = serializers.CharField(source="interviewer.name")

    class Meta:
        model = Interview
        fields = [
            "id", "candidate_id", "candidate", "vacancy", "interviewer", "at", "place", "score",
            "feedback",
        ]  # fmt: skip


class MyInterviewSerializer(InterviewSerializer):
    """The interviewer also needs the resume."""

    files = serializers.SerializerMethodField()
    note = serializers.CharField(source="candidate.note")

    class Meta(InterviewSerializer.Meta):
        fields = [*InterviewSerializer.Meta.fields, "note", "files"]

    def get_files(self, obj) -> list:
        return link_list(obj.candidate, self.context["membership"])


class InterviewInput(serializers.Serializer):
    candidate = TenantField(Candidate)
    interviewer = TenantField(Employee)
    at = serializers.DateTimeField()
    place = text(300)


class InterviewScoreInput(serializers.Serializer):
    score = serializers.IntegerField(min_value=1, max_value=5)
    feedback = text(2000)


# --- reviews and goals ---------------------------
class CriterionSerializer(IdMixin, serializers.ModelSerializer):
    class Meta:
        model = Criterion
        fields = ["id", "name", "whom", "weight", "is_active"]


class RoundSerializer(Ordered, IdMixin, serializers.ModelSerializer):
    people = serializers.IntegerField(read_only=True, default=0)
    done = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = ReviewRound
        fields = ["id", "name", "first", "last", "is_open", "people", "done"]
        read_only_fields = ["is_open"]


class OpenInput(serializers.Serializer):
    is_open = serializers.BooleanField()


class ScoreSerializer(IdMixin, serializers.ModelSerializer):
    class Meta:
        model = ReviewScore
        fields = ["id", "name", "weight", "own", "given"]


class ReviewRow(IdMixin, serializers.ModelSerializer):
    round = serializers.CharField(source="round.name")
    is_open = serializers.BooleanField(source="round.is_open")
    employee = serializers.CharField(source="employee.name")
    employee_id = serializers.UUIDField(source="employee.public_id")
    department = serializers.CharField(source="employee.department.name", default="")
    reviewer = serializers.CharField(source="reviewer.name", default="")
    rating = serializers.FloatField()
    advice_label = serializers.SerializerMethodField()

    class Meta:
        model = Review
        fields = [
            "id", "round", "is_open", "employee", "employee_id", "department", "reviewer",
            "status", "rating", "advice", "advice_label", "raise_percent", "done_at",
        ]  # fmt: skip

    def get_advice_label(self, obj) -> str:
        return obj.get_advice_display() if obj.advice else ""


class ReviewSerializer(ReviewRow):
    scores = ScoreSerializer(many=True)

    class Meta(ReviewRow.Meta):
        fields = [*ReviewRow.Meta.fields, "scores", "own_words", "feedback"]


class OwnReviewSerializer(ReviewSerializer):
    """Nothing of the reviewer's part until it is done. What they suggest to HR stays with HR."""

    class Meta(ReviewSerializer.Meta):
        fields = [f for f in ReviewSerializer.Meta.fields if not f.startswith(("advice", "raise_"))]

    def to_representation(self, obj) -> dict:
        data = super().to_representation(obj)
        if obj.status != Review.Status.DONE:
            data |= {"rating": None, "feedback": ""}
            data["scores"] = [{**x, "given": None} for x in data["scores"]]
        return data


class OwnReviewRow(ReviewRow):
    class Meta(ReviewRow.Meta):
        fields = [f for f in ReviewRow.Meta.fields if not f.startswith(("advice", "raise_"))]


class SelfInput(serializers.Serializer):
    scores = serializers.DictField(
        child=serializers.IntegerField(min_value=1, max_value=5), allow_empty=True
    )
    own_words = text(3000)


class RateInput(serializers.Serializer):
    scores = SelfInput().fields["scores"]
    feedback = text(3000)
    advice = serializers.ChoiceField(Review.Advice.choices, default="", allow_blank=True)
    raise_percent = serializers.DecimalField(
        5, 2, min_value=Decimal(0), max_value=200, required=False, allow_null=True
    )


class ReviewerInput(serializers.Serializer):
    reviewer = TenantField(Employee)


class GoalSerializer(IdMixin, serializers.ModelSerializer):
    employee = TenantField(Employee)
    employee_name = serializers.CharField(source="employee.name", read_only=True)
    target = serializers.DecimalField(12, 2, min_value=Decimal("0.01"))
    reached = serializers.DecimalField(12, 2, min_value=Decimal(0), required=False)

    class Meta:
        model = Goal
        fields = ["id", "employee", "employee_name", "name", "target", "reached", "unit", "due_on"]


class ReachedInput(serializers.Serializer):
    reached = serializers.DecimalField(12, 2, min_value=Decimal(0))


# --- training ---------------------------
class TrainingSerializer(Ordered, IdMixin, serializers.ModelSerializer):
    people = serializers.IntegerField(source="people_count", read_only=True, default=0)
    completed = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Training
        fields = [
            "id", "name", "about", "given_by", "place", "first", "last", "people", "completed",
        ]  # fmt: skip


class TraineeSerializer(IdMixin, serializers.ModelSerializer):
    employee = serializers.CharField(source="employee.name")
    training = serializers.CharField(source="training.name")
    training_id = serializers.UUIDField(source="training.public_id")
    given_by = serializers.CharField(source="training.given_by")
    about = serializers.CharField(source="training.about")
    place = serializers.CharField(source="training.place")
    first = serializers.DateField(source="training.first")
    last = serializers.DateField(source="training.last")
    academy = serializers.CharField(source="academy.name")

    class Meta:
        model = Trainee
        fields = [
            "id", "employee", "training", "training_id", "given_by", "about", "place", "first",
            "last", "status", "score", "academy",
        ]  # fmt: skip


class PeopleInput(serializers.Serializer):
    employees = serializers.ListField(
        child=serializers.UUIDField(), allow_empty=False, max_length=200
    )


class TraineeInput(serializers.Serializer):
    status = serializers.ChoiceField(Trainee.Status.choices)
    score = serializers.IntegerField(min_value=0, max_value=100, required=False, allow_null=True)


# --- what people are lent ---------------------------
class AssetSerializer(IdMixin, serializers.ModelSerializer):
    kind_label = serializers.CharField(source="get_kind_display", read_only=True)
    holder = serializers.CharField(source="holder.name", read_only=True, default="")
    holder_id = serializers.UUIDField(source="holder.public_id", read_only=True, default=None)
    value = serializers.DecimalField(12, 2, min_value=Decimal(0), required=False, allow_null=True)

    class Meta:
        model = Asset
        fields = [
            "id", "name", "kind", "kind_label", "tag", "value", "note", "status", "holder",
            "holder_id",
        ]  # fmt: skip
        read_only_fields = ["status"]


class MyAssetSerializer(AssetSerializer):
    class Meta(AssetSerializer.Meta):
        fields = ["id", "name", "kind_label", "tag"]


class MoveSerializer(IdMixin, serializers.ModelSerializer):
    employee = serializers.CharField(source="employee.name", default="")
    by = serializers.CharField(source="by_user.full_name", default="")

    class Meta:
        model = AssetMove
        fields = ["id", "what", "employee", "day", "note", "by"]


class LendInput(serializers.Serializer):
    employee = TenantField(Employee)
    day = serializers.DateField()
    note = text(300)


class BackInput(serializers.Serializer):
    status = serializers.ChoiceField(["free", "damaged", "gone"], default="free")
    day = serializers.DateField()
    note = text(300)


# --- notices and feedback ---------------------------
class NoticeRow(IdMixin, serializers.ModelSerializer):
    kind_label = serializers.CharField(source="get_kind_display")
    department = serializers.CharField(source="department.name", default="")
    by = serializers.CharField(source="by_user.full_name", default="")
    read = serializers.IntegerField()
    agreed = serializers.IntegerField()

    class Meta:
        model = Notice
        fields = [
            "id", "kind", "kind_label", "title", "department", "must_agree", "by", "created_at",
            "read", "agreed",
        ]  # fmt: skip


class NoticeBody(serializers.ModelSerializer):
    files = serializers.SerializerMethodField()

    def get_files(self, obj) -> list:
        return link_list(obj, self.context["membership"])


class NoticeSerializer(NoticeBody, NoticeRow):
    class Meta(NoticeRow.Meta):
        fields = [*NoticeRow.Meta.fields, "body", "files"]


class MyNoticeRow(NoticeRow):
    read = None
    agreed = None
    is_read = serializers.BooleanField()
    agreed_at = serializers.DateTimeField()

    class Meta(NoticeRow.Meta):
        fields = [
            *[f for f in NoticeRow.Meta.fields if f not in ("read", "agreed")],
            "is_read", "agreed_at",
        ]  # fmt: skip


class MyNoticeSerializer(NoticeBody, MyNoticeRow):
    class Meta(MyNoticeRow.Meta):
        fields = [*MyNoticeRow.Meta.fields, "body", "files"]


class NoticeInput(serializers.Serializer):
    kind = serializers.ChoiceField(Notice.Kind.choices)
    title = serializers.CharField(max_length=150)
    body = RichTextField()
    department = TenantField(Department, required=False, allow_null=True)
    must_agree = serializers.BooleanField(default=False)
    files = serializers.ListField(child=serializers.FileField(), required=False, max_length=5)

    def validate(self, data):
        if not data.get("body") and not data.get("files"):
            raise serializers.ValidationError({"body": "Write something or add a file."})
        return data


class ReaderSerializer(IdMixin, serializers.ModelSerializer):
    """Everyone a notice is for, and whether they read it."""

    name = serializers.CharField()
    read_at = serializers.DateTimeField()
    agreed_at = serializers.DateTimeField()

    class Meta:
        model = Employee
        fields = ["id", "name", "code", "read_at", "agreed_at"]


class FeedbackSerializer(IdMixin, serializers.ModelSerializer):
    kind_label = serializers.CharField(source="get_kind_display")
    employee = serializers.CharField(source="employee.name", default="")

    class Meta:
        model = Feedback
        fields = [
            "id", "kind", "kind_label", "body", "employee", "answer", "closed_at", "created_at",
        ]  # fmt: skip


class FeedbackInput(serializers.Serializer):
    kind = serializers.ChoiceField(Feedback.Kind.choices)
    body = serializers.CharField(max_length=5000)
    is_anonymous = serializers.BooleanField(default=False)


class AnswerInput(serializers.Serializer):
    answer = text(3000)
    close = serializers.BooleanField(default=True)
