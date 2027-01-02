"""Assignments and exams."""

from rest_framework import serializers

from api.serializers import IdMixin, RichTextField, TenantField
from assignments.models import Assignment, Submission
from assignments.selectors import state
from common.richtext import has_text
from courses import files
from courses.models import Course, Lesson, Subject
from courses.selectors import trainer_names
from exams import grades
from exams.models import REATTEND_COOLDOWN_DAYS, Answer, Attempt, Exam, ExamActivity, Question


class FileSerializer(IdMixin, serializers.Serializer):
    """Needs `membership` in the context: links are signed for that person."""

    file_name = serializers.CharField()
    size = serializers.IntegerField()
    view = serializers.SerializerMethodField()
    link = serializers.SerializerMethodField()

    def get_view(self, obj) -> str:
        return files.viewer(obj.file_name)

    def get_link(self, obj) -> str:
        return files.link_for(obj, self.context["membership"])


# --- assignments -----------------------------------------------------------------------
class AssignmentSerializer(IdMixin, serializers.ModelSerializer):
    subject = TenantField(Subject)
    lesson = TenantField(Lesson, required=False, allow_null=True)
    subject_title = serializers.CharField(source="subject.title", read_only=True)
    lesson_title = serializers.CharField(source="lesson.title", read_only=True, default="")
    course_id = serializers.UUIDField(source="subject.course.public_id", read_only=True)
    course_title = serializers.CharField(source="subject.course.title", read_only=True)
    instructions = RichTextField()
    handed_in = serializers.IntegerField(read_only=True, default=0)
    to_mark = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Assignment
        fields = [
            "id", "subject", "subject_title", "lesson", "lesson_title", "course_id",
            "course_title", "title", "instructions", "answer_type", "max_marks", "due_at",
            "allow_late", "is_published", "handed_in", "to_mark",
        ]  # fmt: skip

    def validate(self, data):
        if self.instance:
            data.pop("subject", None)  # it stays where it is
        subject = data.get("subject") or self.instance.subject
        lesson = data.get("lesson")
        if lesson and lesson.subject_id != subject.pk:
            raise serializers.ValidationError({"lesson": ["Choose a lesson of this subject."]})
        return data


class SubmissionRow(IdMixin, serializers.ModelSerializer):
    student = serializers.CharField(source="enrollment.student.user.full_name")
    assignment = serializers.CharField(source="assignment.title")
    assignment_id = serializers.UUIDField(source="assignment.public_id")
    max_marks = serializers.IntegerField(source="assignment.max_marks")
    course = serializers.CharField(source="assignment.subject.course.title")
    course_id = serializers.UUIDField(source="assignment.subject.course.public_id")
    trainer_names = serializers.SerializerMethodField()

    def get_trainer_names(self, obj) -> list[str]:
        return trainer_names(obj.assignment.subject.course)

    class Meta:
        model = Submission
        fields = [
            "id", "student", "course", "course_id", "trainer_names", "assignment",
            "assignment_id", "max_marks", "status", "submitted_at", "is_late", "marks",
        ]  # fmt: skip
        read_only_fields = fields


class SubmissionSerializer(SubmissionRow):
    instructions = serializers.CharField(source="assignment.instructions")
    files = FileSerializer(many=True)
    graded_by = serializers.CharField(source="graded_by.full_name", default="")

    class Meta(SubmissionRow.Meta):
        fields = [
            *SubmissionRow.Meta.fields, "instructions", "text", "files", "feedback",
            "graded_by", "graded_at",
        ]  # fmt: skip
        read_only_fields = fields


class GradeInput(serializers.Serializer):
    marks = serializers.DecimalField(max_digits=6, decimal_places=2, min_value=0)
    feedback = serializers.CharField(max_length=5000, required=False, allow_blank=True, default="")


class FeedbackInput(serializers.Serializer):
    feedback = serializers.CharField(max_length=5000)


class WorkInput(serializers.Serializer):
    text = RichTextField(default="")
    hand_in = serializers.BooleanField(default=False)


class MyAssignmentRow(IdMixin, serializers.ModelSerializer):
    """One assignment as one student sees it."""

    subject = serializers.CharField(source="subject.title")
    subject_id = serializers.UUIDField(source="subject.public_id")
    lesson = serializers.CharField(source="lesson.title", default="")
    state = serializers.SerializerMethodField()
    marks = serializers.SerializerMethodField()

    class Meta:
        model = Assignment
        fields = [
            "id", "title", "subject", "subject_id", "lesson", "due_at", "allow_late", "max_marks",
            "state", "marks",
        ]  # fmt: skip
        read_only_fields = fields

    def get_state(self, obj) -> str:
        return state(obj)

    def get_marks(self, obj) -> str | None:
        mine = obj.mine[0] if obj.mine else None
        return str(mine.marks) if mine and mine.marks is not None else None


class AssignmentMarksRow(MyAssignmentRow):
    """A line of a score card."""

    score = serializers.SerializerMethodField()

    class Meta(MyAssignmentRow.Meta):
        fields = ["id", "title", "subject", "max_marks", "state", "score"]
        read_only_fields = fields

    lesson = subject_id = marks = None

    def get_score(self, obj) -> dict | None:
        mine = obj.mine[0] if obj.mine else None
        if mine is None or mine.status != Submission.Status.GRADED:
            return None
        return grades.result(mine.marks, obj.max_marks)


class MyAssignmentSerializer(MyAssignmentRow):
    work = serializers.SerializerMethodField()

    class Meta(MyAssignmentRow.Meta):
        fields = [*MyAssignmentRow.Meta.fields, "instructions", "answer_type", "work"]
        read_only_fields = fields

    def get_work(self, obj) -> dict:
        mine = obj.mine[0] if obj.mine else Submission()
        attached = mine.files.all() if mine.pk else []
        return {
            "text": mine.text,
            "files": FileSerializer(attached, many=True, context=self.context).data,
            "submitted_at": mine.submitted_at,
            "is_late": mine.is_late,
            "feedback": mine.feedback,
        }


# --- exams -----------------------------------------------------------------------------
class ExamLessonSerializer(IdMixin, serializers.ModelSerializer):
    subject = serializers.CharField(source="subject.title")

    class Meta:
        model = Lesson
        fields = ["id", "title", "subject", "is_published"]


class ExamSerializer(IdMixin, serializers.ModelSerializer):
    course = TenantField(Course)
    course_title = serializers.CharField(source="course.title", read_only=True)
    lessons = TenantField(Lesson, many=True, allow_empty=False)
    instructions = RichTextField()
    questions_count = serializers.IntegerField(read_only=True, default=0)
    total_marks = serializers.DecimalField(
        max_digits=8, decimal_places=2, read_only=True, default=0
    )
    requests = serializers.IntegerField(read_only=True, default=0)
    to_mark = serializers.IntegerField(read_only=True, default=0)
    taken = serializers.IntegerField(read_only=True, default=0)
    reattend_wait_days = serializers.IntegerField(read_only=True, default=REATTEND_COOLDOWN_DAYS)

    class Meta:
        model = Exam
        fields = [
            "id", "course", "course_title", "lessons", "title", "instructions",
            "duration_minutes", "pass_percentage", "max_attempts", "needs_approval",
            "reattend_wait_days", "is_published", "questions_count", "total_marks", "requests",
            "to_mark", "taken",
        ]  # fmt: skip
        read_only_fields = ["is_published"]
        extra_kwargs = {"pass_percentage": {"required": False}}

    def validate(self, data):
        if self.instance:
            data.pop("course", None)
        return data

    def to_representation(self, obj):
        covered = obj.lessons.all()
        # The same choice as `with_first_subject`.
        first = min((x.subject for x in covered), key=lambda s: (s.order, s.pk), default=None)
        out = super().to_representation(obj)
        return {
            **out,
            "questions_count": out["questions_count"] or 0,
            "lessons": ExamLessonSerializer(covered, many=True).data,
            "subject": first and first.public_id,
            "subject_title": first.title if first else "",
        }


class QuestionSerializer(IdMixin, serializers.ModelSerializer):
    """For the people who set the exam: includes the right answers."""

    exam = TenantField(Exam, write_only=True)
    prompt = RichTextField(required=True, allow_blank=False)
    options = serializers.ListField(
        child=serializers.CharField(max_length=500), max_length=8, required=False
    )
    correct = serializers.ListField(
        child=serializers.IntegerField(min_value=0), max_length=8, required=False
    )

    class Meta:
        model = Question
        fields = ["id", "exam", "kind", "prompt", "options", "correct", "marks", "negative_marks"]

    def validate_prompt(self, value):
        if not has_text(value):
            raise serializers.ValidationError("Type the question.")
        return value

    def validate(self, data):
        if self.instance:
            data.pop("exam", None)
        get = lambda key, other=None: data.get(key, getattr(self.instance, key, other))  # noqa: E731
        if not get("marks", 1):
            raise serializers.ValidationError({"marks": ["Give at least some marks."]})
        kind, options, correct = get("kind"), get("options") or [], set(get("correct") or [])
        if kind == Question.Kind.TEXT:
            return {**data, "options": [], "correct": [], "negative_marks": 0}
        if len(options) < 2:
            raise serializers.ValidationError({"options": ["Give at least two choices."]})
        if len(set(options)) < len(options):
            raise serializers.ValidationError({"options": ["Two choices are the same."]})
        if not correct or max(correct) >= len(options):
            raise serializers.ValidationError({"correct": ["Mark the right answer."]})
        if kind == Question.Kind.SINGLE and len(correct) > 1:
            raise serializers.ValidationError({"correct": ["Mark only one right answer."]})
        return {**data, "options": options, "correct": sorted(correct)}


class AttemptRow(IdMixin, serializers.ModelSerializer):
    """One sitting, as the trainer sees it."""

    student = serializers.CharField(source="enrollment.student.user.full_name")
    exam = serializers.CharField(source="exam.title")
    exam_id = serializers.UUIDField(source="exam.public_id")
    course = serializers.CharField(source="exam.course.title")
    course_id = serializers.UUIDField(source="exam.course.public_id")
    trainer_names = serializers.SerializerMethodField()

    def get_trainer_names(self, obj) -> list[str]:
        return trainer_names(obj.exam.course)

    class Meta:
        model = Attempt
        fields = [
            "id", "student", "exam", "exam_id", "course", "course_id", "trainer_names",
            "status", "wanted_at", "note", "is_reschedule", "is_reattend", "rescheduled_at",
            "reschedule_count",
            "opens_at", "closes_at", "missed_at", "reply", "started_at", "submitted_at",
            "score", "max_score", "percent", "passed",
        ]  # fmt: skip
        read_only_fields = fields


class RescheduleAttemptInput(serializers.Serializer):
    opens_at = serializers.DateTimeField()
    reply = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")


class DecideInput(serializers.Serializer):
    approve = serializers.BooleanField()
    opens_at = serializers.DateTimeField(required=False, allow_null=True, default=None)
    reply = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")

    def validate(self, data):
        if not data["approve"] and not data["reply"]:
            raise serializers.ValidationError({"reply": ["Say why."]})
        return data


class MarkItem(serializers.Serializer):
    question = serializers.UUIDField()
    marks = serializers.DecimalField(max_digits=6, decimal_places=2, min_value=0)
    comment = serializers.CharField(max_length=2000, required=False, allow_blank=True, default="")


class MarkInput(serializers.Serializer):
    answers = MarkItem(many=True, allow_empty=False)


class RequestInput(serializers.Serializer):
    wanted_at = serializers.DateTimeField()
    note = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")


class ReattendInput(serializers.Serializer):
    wanted_at = serializers.DateTimeField(required=False, allow_null=True, default=None)
    note = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")


class AnswerItem(serializers.Serializer):
    question = serializers.UUIDField()
    chosen = serializers.ListField(
        child=serializers.IntegerField(min_value=0, max_value=7), max_length=8, default=list
    )
    text = RichTextField(default="")


class AnswersInput(serializers.Serializer):
    answers = serializers.ListField(child=AnswerItem(), max_length=100)


class MyAttemptSerializer(IdMixin, serializers.ModelSerializer):
    class Meta:
        model = Attempt
        fields = [
            "id", "status", "wanted_at", "note", "is_reschedule", "is_reattend",
            "rescheduled_at", "reschedule_count", "opens_at", "closes_at", "missed_at",
            "reply", "started_at", "ends_at", "submitted_at", "score", "max_score",
            "percent", "passed",
        ]  # fmt: skip
        read_only_fields = fields


class ExamActivitySerializer(IdMixin, serializers.ModelSerializer):
    action_label = serializers.CharField(source="get_action_display", read_only=True)
    actor = serializers.CharField(source="actor.full_name", default="")
    attempt_id = serializers.UUIDField(source="attempt.public_id", default=None)

    class Meta:
        model = ExamActivity
        fields = [
            "id", "action", "action_label", "attempt_id", "actor", "note", "details", "created_at",
        ]  # fmt: skip
        read_only_fields = fields


class ExamActivityRowSerializer(IdMixin, serializers.ModelSerializer):
    action_label = serializers.CharField(source="get_action_display", read_only=True)
    actor = serializers.CharField(source="actor.full_name", default="")
    attempt_id = serializers.UUIDField(source="attempt.public_id", default=None)
    student = serializers.CharField(source="enrollment.student.user.full_name", read_only=True)
    enrollment_id = serializers.UUIDField(source="enrollment.public_id", read_only=True)
    exam = serializers.CharField(source="exam.title", read_only=True)
    exam_id = serializers.UUIDField(source="exam.public_id", read_only=True)

    class Meta:
        model = ExamActivity
        fields = [
            "id", "student", "enrollment_id", "exam", "exam_id", "action", "action_label",
            "attempt_id", "actor", "note", "details", "created_at",
        ]  # fmt: skip
        read_only_fields = fields


class MyExamSerializer(IdMixin, serializers.ModelSerializer):
    """An exam as one student sees it. Needs `status` in the context: {exam id: status}."""

    lessons = ExamLessonSerializer(many=True)
    questions_count = serializers.IntegerField()
    total_marks = serializers.DecimalField(max_digits=8, decimal_places=2)

    class Meta:
        model = Exam
        fields = [
            "id", "title", "instructions", "lessons", "duration_minutes", "pass_percentage",
            "max_attempts", "needs_approval", "questions_count", "total_marks",
        ]  # fmt: skip
        read_only_fields = fields

    def to_representation(self, obj):
        info = dict(self.context["status"][obj.pk])
        for key in ("attempt", "best", "last"):
            info[key] = MyAttemptSerializer(info[key]).data if info[key] else None
        info["activities"] = ExamActivitySerializer(info["activities"], many=True).data
        return {**super().to_representation(obj), **info}


def paper(attempt: Attempt, membership, *, key: bool) -> list[dict]:
    """The questions of one sitting with the student's answers. `key` adds the right answers,
    which only the people marking it may see."""
    given = {x.question_id: x for x in attempt.answers.prefetch_related("files")}
    rows = []
    for q in attempt.exam.questions.all():
        x = given.get(q.pk) or Answer()
        attached = x.files.all() if x.pk else []
        row = {
            "id": str(q.public_id),
            "kind": q.kind,
            "prompt": q.prompt,
            "options": q.options,
            "marks": str(q.marks),
            "negative_marks": str(q.negative_marks),
            "chosen": x.chosen,
            "text": x.text,
            "files": FileSerializer(attached, many=True, context={"membership": membership}).data,
        }
        if key or attempt.status == Attempt.Status.MARKED:
            row |= {"got": None if x.marks is None else str(x.marks), "comment": x.comment}
        if key:
            row["correct"] = q.correct
        rows.append(row)
    return rows
