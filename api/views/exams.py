from django.db.models import Count, Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from api.pagination import DefaultPagination
from api.permissions import ANY_MEMBER
from api.views.assignments import uploaded
from api.views.base import SummaryMixin, TenantViewSet
from api.views.courses import check_teaches
from api.views.learn import check_subject_access, open_course
from api.work_serializers import (
    AnswersInput,
    AttemptRow,
    DecideInput,
    ExamActivityRowSerializer,
    ExamActivitySerializer,
    ExamSerializer,
    FileSerializer,
    MarkInput,
    MyAttemptSerializer,
    MyExamSerializer,
    QuestionSerializer,
    ReattendInput,
    RequestInput,
    RescheduleAttemptInput,
    paper,
)
from assignments.models import Submission
from common import audit
from common.exceptions import BusinessError
from courses.models import Subject
from courses.selectors import courses_for
from courses.services import add_item, move_item
from exams import grades, selectors, services
from exams.models import Attempt, Exam, Question
from progress.selectors import has_progress


class ExamViewSet(SummaryMixin, TenantViewSet):
    required = {
        "list": "exam.view",
        "summary": "exam.view",
        "retrieve": "exam.view",
        "create": "exam.create",
        "partial_update": "exam.update",
        "destroy": "exam.update",
        "publish": "exam.publish",
        "unpublish": "exam.publish",
        "activities": "exam.view",
    }
    search = ["title", "course__title"]
    filters = {
        "course": "course__public_id",
        "trainer": "course__coursetrainer__trainer__public_id",
    }
    sortable = {"title": "title", "added": "created_at"}
    by_subject = ["course__title", "course_id", "first_subject_order", "first_subject"]

    def states(self):
        return selectors.exam_states()

    def get_queryset(self):
        return self._about(selectors.exams_for(self.request.membership))

    def rows_to_count(self):
        return self._about(selectors.exams_in_scope(self.request.membership))

    def _about(self, found):
        if self.request.query_params.get("group") == "subject":
            found = selectors.with_first_subject(found)
        if lesson := self.request.query_params.get("lesson"):
            found = found.filter(pk__in=Exam.objects.filter(lessons__public_id=lesson).values("pk"))
        if subject := self.request.query_params.get("subject"):
            covers = Exam.objects.filter(lessons__subject__public_id=subject)
            found = found.filter(pk__in=covers.values("pk"))
        return found

    def _one(self) -> Response:
        exam = self.get_object()
        questions = QuestionSerializer(exam.questions.all(), many=True).data
        return Response({**ExamSerializer(exam).data, "questions": questions})

    def list(self, request):
        return self.paginated(self.filter_queryset(self.get_queryset()), ExamSerializer)

    def retrieve(self, request, public_id):
        return self._one()

    def create(self, request):
        data = self.valid(ExamSerializer)
        course = data.pop("course")
        check_teaches(request, course)
        exam = services.create_exam(course, actor=request.user, **data)
        return Response(ExamSerializer(exam).data, status=201)

    def partial_update(self, request, public_id):
        exam = self.get_object()
        data = self.valid(ExamSerializer, instance=exam, partial=True)
        services.update_exam(exam, actor=request.user, **data)
        return self._one()

    def destroy(self, request, public_id):
        exam = self.get_object()
        if has_progress(exam):
            raise BusinessError("Students have taken this exam. Unpublish it instead.")
        audit.record("exam.deleted", exam, actor=request.user, academy=exam.academy)
        exam.delete()
        return Response(status=204)

    @action(detail=True, methods=["post"])
    def publish(self, request, public_id):
        services.set_published(self.get_object(), True, actor=request.user)
        return self._one()

    @action(detail=True, methods=["post"])
    def unpublish(self, request, public_id):
        services.set_published(self.get_object(), False, actor=request.user)
        return self._one()

    @action(detail=True, methods=["get"])
    def activities(self, request, public_id):
        exam = self.get_object()
        rows = selectors.activities_for(request.membership, exam=exam)
        if enrollment_id := request.query_params.get("enrollment"):
            rows = rows.filter(enrollment__public_id=enrollment_id)
        if action_name := request.query_params.get("action"):
            rows = rows.filter(action=action_name)
        if attempt_id := request.query_params.get("attempt"):
            rows = rows.filter(attempt__public_id=attempt_id)
        return self.paginated(rows, ExamActivityRowSerializer)


class QuestionViewSet(TenantViewSet):
    required = dict.fromkeys(["create", "partial_update", "destroy", "move"], "question.manage")

    def get_queryset(self):
        mine = courses_for(self.request.membership)
        return Question.objects.filter(exam__course__in=mine).select_related("exam")

    def create(self, request):
        data = self.valid(QuestionSerializer)
        exam = data.pop("exam")
        check_teaches(request, exam.course)
        services.check_can_change_questions(exam)
        q = add_item(Question, exam, **data)
        audit.record("question.created", q, actor=request.user, academy=exam.academy)
        return Response(QuestionSerializer(q).data, status=201)

    def partial_update(self, request, public_id):
        question = self.get_object()
        s = QuestionSerializer(question, data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        services.check_can_change_questions(question.exam)
        s.save()
        audit.record(
            "question.updated", question, actor=request.user, academy=question.exam.academy
        )
        return Response(s.data)

    def destroy(self, request, public_id):
        services.remove_question(self.get_object(), actor=request.user)
        return Response(status=204)

    @action(detail=True, methods=["post"])
    def move(self, request, public_id):
        step = {"up": -1, "down": 1}.get(request.data.get("direction"))
        if step is None:
            raise serializers.ValidationError({"direction": ["Use up or down."]})
        question = self.get_object()
        services.check_can_change_questions(question.exam)
        move_item(question, step)
        audit.record("question.moved", question, actor=request.user, academy=question.exam.academy)
        return Response(status=204)


class AttemptViewSet(TenantViewSet):
    """Requests for a time, and exams handed in."""

    required = {
        "list": "exam.view",
        "retrieve": "exam.results_view",
        "decide": "exam_request.decide",
        "reschedule": "exam_request.decide",
        "mark": "exam.grade",
        "activities": "exam.view",
    }
    search = ["enrollment__student__user__full_name", "exam__title"]
    filters = {
        "course": "exam__course__public_id",
        "exam": "exam__public_id",
        "enrollment": "enrollment__public_id",
        "student": "enrollment__student__public_id",
        "status": "status",
    }
    sortable = {"added": "created_at", "wanted": "wanted_at", "handed_in": "submitted_at"}

    def get_queryset(self):
        return selectors.attempts_for(self.request.membership)

    def _one(self, request) -> Response:
        a = self.get_object()
        begun = a.status in (Attempt.Status.SUBMITTED, Attempt.Status.MARKED)
        questions = paper(a, request.membership, key=True) if begun else []
        activities = ExamActivitySerializer(
            selectors.student_activities(a.exam, a.enrollment), many=True
        ).data
        return Response({**AttemptRow(a).data, "questions": questions, "activities": activities})

    def list(self, request):
        scope = {"exam__course__in": courses_for(request.membership)}
        services.submit_overdue(**scope)
        services.mark_missed_attempts(**scope)
        services.send_due_reminders(**scope)
        return self.paginated(self.filter_queryset(self.get_queryset()), AttemptRow)

    def retrieve(self, request, public_id):
        return self._one(request)

    @action(detail=True, methods=["post"])
    def decide(self, request, public_id):
        services.decide_request(self.get_object(), actor=request.user, **self.valid(DecideInput))
        return Response(status=204)

    @action(detail=True, methods=["post"])
    def reschedule(self, request, public_id):
        attempt = services.reschedule_attempt(
            self.get_object(), actor=request.user, **self.valid(RescheduleAttemptInput)
        )
        return Response(AttemptRow(attempt).data)

    @action(detail=True, methods=["post"])
    def mark(self, request, public_id):
        services.mark(self.get_object(), actor=request.user, **self.valid(MarkInput))
        return self._one(request)

    @action(detail=True, methods=["get"])
    def activities(self, request, public_id):
        a = self.get_object()
        rows = selectors.activities_for(request.membership, exam=a.exam, enrollment=a.enrollment)
        return self.paginated(rows, ExamActivityRowSerializer)


# --- for students --------------------------------------------------------------------
class MyExamsView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request, course_id):
        enrollment = open_course(request, course_id)
        services.submit_overdue(enrollment=enrollment)
        services.mark_missed_attempts(enrollment=enrollment)
        services.send_due_reminders(enrollment=enrollment)
        rows = selectors.my_exams(enrollment)
        if subject := request.query_params.get("subject"):
            covers = Exam.objects.filter(lessons__subject__public_id=subject)
            rows = rows.filter(pk__in=covers.values("pk"))
        pages = DefaultPagination()
        page = pages.paginate_queryset(rows, request, view=self)
        lessons = selectors.finished_lessons(enrollment) if page else {}
        status = {e.pk: selectors.status(e, enrollment, lessons) for e in page}
        data = MyExamSerializer(page, many=True, context={"status": status}).data
        return pages.get_paginated_response(data)


def _mine(request, exam_id):
    found = get_object_or_404(
        Exam.objects.filter(is_published=True).select_related("course").prefetch_related("lessons"),
        public_id=exam_id,
    )
    enrollment = open_course(request, found.course.public_id)
    for lesson in found.lessons.all():
        check_subject_access(enrollment, lesson.subject_id)
    services.submit_overdue(enrollment=enrollment)
    services.mark_missed_attempts(enrollment=enrollment)
    services.send_due_reminders(enrollment=enrollment)
    return found, enrollment


class MyExamView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request, exam_id):
        found, enrollment = _mine(request, exam_id)
        exam = selectors.my_exams(enrollment).get(pk=found.pk)
        context = {"status": {exam.pk: selectors.status(exam, enrollment)}}
        return Response(MyExamSerializer(exam, context=context).data)


class RequestView(APIView):
    """Ask for a time to sit the exam, or take the request back."""

    required = {"post": ANY_MEMBER, "delete": ANY_MEMBER}

    def post(self, request, exam_id):
        s = RequestInput(data=request.data)
        s.is_valid(raise_exception=True)
        services.request_time(*_mine(request, exam_id), **s.validated_data)
        return Response(status=204)

    def delete(self, request, exam_id):
        services.cancel_request(*_mine(request, exam_id))
        return Response(status=204)


class RescheduleView(APIView):
    """Reschedule a requested, scheduled, ready, declined or missed exam."""

    required = {"post": ANY_MEMBER}

    def post(self, request, exam_id):
        s = RequestInput(data=request.data)
        s.is_valid(raise_exception=True)
        attempt = services.reschedule(*_mine(request, exam_id), **s.validated_data)
        return Response(MyAttemptSerializer(attempt).data)


class ReattendView(APIView):
    """Reattend an already-attended exam after the 3-day cooldown."""

    required = {"post": ANY_MEMBER}

    def post(self, request, exam_id):
        s = ReattendInput(data=request.data)
        s.is_valid(raise_exception=True)
        attempt = services.reattend(*_mine(request, exam_id), **s.validated_data)
        return Response(
            {
                "id": attempt.public_id,
                "status": attempt.status,
                "attempt": MyAttemptSerializer(attempt).data,
            }
        )


class MyExamActivitiesView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request, exam_id):
        exam, enrollment = _mine(request, exam_id)
        pages = DefaultPagination()
        rows = selectors.student_activities(exam, enrollment)
        page = pages.paginate_queryset(rows, request, view=self)
        return pages.get_paginated_response(ExamActivitySerializer(page, many=True).data)


class StartView(APIView):
    required = {"post": ANY_MEMBER}

    def post(self, request, exam_id):
        attempt = services.start(*_mine(request, exam_id))
        return Response({"id": attempt.public_id})


def _my_attempt(request, attempt_id) -> Attempt:
    a = get_object_or_404(
        Attempt.objects.filter(enrollment__student=request.membership, status__in=Attempt.TAKEN)
        .select_related("exam__course")
        .prefetch_related("exam__lessons"),
        public_id=attempt_id,
    )
    enrollment = open_course(request, a.exam.course.public_id)
    for lesson in a.exam.lessons.all():
        check_subject_access(enrollment, lesson.subject_id)
    services.submit_overdue(pk=a.pk)
    a.refresh_from_db(fields=["status", "score", "submitted_at", "marked_at"])
    return a


class MyAttemptView(APIView):
    """The exam paper while it runs, and the result once it has been marked."""

    required = {"get": ANY_MEMBER, "put": ANY_MEMBER}

    def get(self, request, attempt_id):
        a = _my_attempt(request, attempt_id)
        started = a.status == Attempt.Status.STARTED
        hidden = a.status == Attempt.Status.SUBMITTED
        left = max(0, int((a.ends_at - timezone.now()).total_seconds())) if started else 0
        return Response(
            {
                **MyAttemptSerializer(a).data,
                "exam": a.exam.title,
                "exam_id": a.exam.public_id,
                "instructions": a.exam.instructions,
                "seconds_left": left,
                "questions": [] if hidden else paper(a, request.membership, key=False),
            }
        )

    def put(self, request, attempt_id):
        s = AnswersInput(data=request.data)
        s.is_valid(raise_exception=True)
        services.save_answers(_my_attempt(request, attempt_id), s.validated_data["answers"])
        return Response(status=204)


class SubmitView(APIView):
    required = {"post": ANY_MEMBER}

    def post(self, request, attempt_id):
        return Response({"status": services.submit(_my_attempt(request, attempt_id)).status})


class AnswerFilesView(APIView):
    required = {"post": ANY_MEMBER, "delete": ANY_MEMBER}
    parser_classes = [MultiPartParser]

    def post(self, request, attempt_id):
        question = serializers.UUIDField().run_validation(request.data.get("question"))
        item = services.add_file(_my_attempt(request, attempt_id), question, uploaded(request))
        context = {"membership": request.membership}
        return Response(FileSerializer(item, context=context).data, status=201)

    def delete(self, request, attempt_id, file_id):
        services.remove_file(_my_attempt(request, attempt_id), file_id)
        return Response(status=204)


def marks_of(enrollment) -> dict:
    """For a score card: best result per exam, and assignment marks per subject."""
    services.submit_overdue(enrollment=enrollment)
    # At most MAX_ITEMS exams can exist in a course.
    exams = []
    for exam in selectors.my_exams(enrollment):
        marked = [a for a in exam.mine if a.status == Attempt.Status.MARKED and a.max_score]
        best = max(marked, key=lambda a: a.score / a.max_score, default=None)
        last = next((a.status for a in exam.mine if a.status in Attempt.TAKEN), "")
        exams.append(
            {
                "id": exam.public_id,
                "title": exam.title,
                "subjects": sorted({x.subject.title for x in exam.lessons.all()}),
                "total_marks": exam.total_marks or 0,
                # Of the sitting that counts, or else of the last one.
                "status": "marked" if best else last,
                "result": MyAttemptSerializer(best).data if best else None,
                "score": grades.result(best.score, best.max_score, best.passed) if best else None,
            }
        )
    mine = Q(assignments__is_published=True)
    done = mine & Q(assignments__submissions__enrollment=enrollment)
    graded = done & Q(assignments__submissions__status=Submission.Status.GRADED)
    subjects_qs = Subject.objects.filter(course=enrollment.course, is_published=True)
    if enrollment.access_scope == "subjects":
        unlocked_ids = enrollment.subject_accesses.exclude(payment_status="pending").values(
            "subject_id"
        )
        subjects_qs = subjects_qs.filter(pk__in=unlocked_ids)
    subjects = (
        subjects_qs.annotate(
            assignments_total=Count("assignments", filter=mine, distinct=True),
            handed_in=Count(
                "assignments",
                filter=done & Q(assignments__submissions__status__in=Submission.HANDED_IN),
                distinct=True,
            ),
            marks=Sum("assignments__submissions__marks", filter=graded),
            out_of=Sum("assignments__max_marks", filter=graded),
        )
        .filter(assignments_total__gt=0)
        .order_by("order", "id")
    )
    rows = [
        {
            "id": s.public_id,
            "title": s.title,
            "total": s.assignments_total,
            "handed_in": s.handed_in,
            "marks": s.marks,
            "out_of": s.out_of,
        }
        for s in subjects
    ]
    for_exams = grades.total(e["score"] for e in exams)
    for_assignments = grades.total(grades.result(s.marks, s.out_of) for s in subjects)
    totals = {
        "exams": for_exams,
        "assignments": for_assignments,
        "all": grades.total([for_exams, for_assignments]),
    }
    return {"exams": exams, "assignments": rows, "totals": totals}


class MyMarksView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request, course_id):
        return Response(marks_of(open_course(request, course_id)))
