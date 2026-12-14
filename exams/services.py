from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from common import audit
from common.exceptions import BusinessError
from common.richtext import has_text
from courses import files
from courses.models import Course
from courses.services import MAX_ITEMS
from enrollments.models import Enrollment
from exams import selectors
from exams.models import Answer, AnswerFile, Attempt, Exam, Question

START_WINDOW = timedelta(hours=2)  # how long after the agreed time an exam can be started
SPARE = timedelta(seconds=30)  # for a slow network when time runs out
S = Attempt.Status


# --- building an exam ----------------------------------------------------------------
def _check_lessons(course: Course, lessons: list) -> None:
    if any(lesson.subject.course_id != course.pk for lesson in lessons):
        raise BusinessError("Choose lessons from this course.")


@transaction.atomic
def create_exam(course: Course, *, actor, lessons: list, **data) -> Exam:
    _check_lessons(course, lessons)
    Course.objects.select_for_update().get(pk=course.pk)
    if Exam.objects.filter(course=course).count() >= MAX_ITEMS:
        raise BusinessError(f"You can add up to {MAX_ITEMS} exams to a course.")
    data.setdefault("pass_percentage", course.pass_percentage)
    exam = Exam.objects.create(
        academy_id=course.academy_id, course=course, created_by=actor, **data
    )
    exam.lessons.set(lessons)
    return exam


@transaction.atomic
def update_exam(exam: Exam, *, lessons: list | None = None, **data) -> Exam:
    for key, value in data.items():
        setattr(exam, key, value)
    exam.save()
    if lessons is not None:
        _check_lessons(exam.course, lessons)
        exam.lessons.set(lessons)
    return exam


@transaction.atomic
def set_published(exam: Exam, published: bool, *, actor) -> Exam:
    if published and not exam.questions.exists():
        raise BusinessError("Add a question before publishing.")
    if published and not exam.lessons.exists():
        raise BusinessError("Choose at least one lesson before publishing.")
    exam.is_published = published
    exam.save(update_fields=["is_published", "updated_at"])
    action = "exam.published" if published else "exam.unpublished"
    audit.record(action, exam, actor=actor, academy=exam.academy)
    return exam


def check_can_change_questions(exam: Exam) -> None:
    if Attempt.objects.filter(exam=exam, status__in=Attempt.TAKEN).exists():
        raise BusinessError("Students have taken this exam, so its questions cannot change.")


def remove_question(question: Question) -> None:
    check_can_change_questions(question.exam)
    if question.exam.is_published and question.exam.questions.count() == 1:
        raise BusinessError("Unpublish the exam before removing its last question.")
    question.delete()


# --- taking it -----------------------------------------------------------------------
def _lock(enrollment: Enrollment) -> None:
    """One change to a student's exams at a time, so two taps cannot use two attempts."""
    Enrollment.objects.select_for_update().get(pk=enrollment.pk)


@transaction.atomic
def request_time(exam: Exam, enrollment: Enrollment, *, wanted_at, note: str) -> Attempt:
    _lock(enrollment)
    info = selectors.status(exam, enrollment)
    if not info["can_request"]:
        raise BusinessError("You cannot ask for a time now.")
    if wanted_at <= timezone.now():
        raise BusinessError("Choose a time in the future.")
    attempt = Attempt.objects.filter(
        exam=exam, enrollment=enrollment, status__in=Attempt.WAITING
    ).first() or Attempt(academy_id=exam.academy_id, exam=exam, enrollment=enrollment)
    attempt.status, attempt.wanted_at, attempt.note = S.REQUESTED, wanted_at, note
    attempt.opens_at = attempt.closes_at = attempt.decided_by = None
    attempt.reply = ""
    attempt.save()
    return attempt


@transaction.atomic
def cancel_request(exam: Exam, enrollment: Enrollment) -> None:
    _lock(enrollment)
    Attempt.objects.filter(exam=exam, enrollment=enrollment, status__in=Attempt.WAITING).delete()


@transaction.atomic
def decide_request(attempt: Attempt, *, actor, approve: bool, opens_at, reply: str) -> Attempt:
    a = Attempt.objects.select_for_update(of=("self",)).select_related("academy").get(pk=attempt.pk)
    if a.status not in Attempt.WAITING:
        raise BusinessError("This exam has already been started.")
    if approve:
        a.opens_at = opens_at or a.wanted_at
        a.closes_at = a.opens_at + START_WINDOW
        if a.closes_at <= timezone.now():
            raise BusinessError("That time has passed. Choose a later one.")
    a.status = S.APPROVED if approve else S.DECLINED
    a.reply, a.decided_by = reply, actor
    a.save()
    action = "exam.request_approved" if approve else "exam.request_declined"
    audit.record(action, a, actor=actor, academy=a.academy, reason=reply)
    return a


@transaction.atomic
def start(exam: Exam, enrollment: Enrollment) -> Attempt:
    _lock(enrollment)
    info = selectors.status(exam, enrollment)
    if info["state"] == "in_progress":
        return info["attempt"]
    if info["state"] == "locked":
        names = ", ".join(lesson["title"] for lesson in info["missing"])
        raise BusinessError(f"Complete these lessons first: {names}." if names else "Not open yet.")
    if not info["can_start"]:
        raise BusinessError("You cannot start this exam now.")
    total = exam.questions.aggregate(v=Sum("marks"))["v"]
    if total is None:
        raise BusinessError("This exam has no questions yet.")
    now = timezone.now()
    a = Attempt.objects.filter(
        exam=exam, enrollment=enrollment, status__in=Attempt.WAITING
    ).first() or Attempt(academy_id=exam.academy_id, exam=exam, enrollment=enrollment)
    a.status, a.started_at, a.max_score = S.STARTED, now, total
    a.ends_at = now + timedelta(minutes=exam.duration_minutes)
    a.save()
    return a


def _running(attempt: Attempt) -> Attempt:
    """The attempt, locked, while the student may still write in it."""
    a = Attempt.objects.select_for_update(of=("self",)).select_related("exam").get(pk=attempt.pk)
    if a.status != S.STARTED:
        raise BusinessError("This exam has been submitted.")
    if timezone.now() > a.ends_at + SPARE:
        raise BusinessError("Time is up. Your exam has been submitted.")
    return a


@transaction.atomic
def save_answers(attempt: Attempt, answers: list[dict]) -> None:
    """`answers`: question (public ID), chosen, text. Sent every few seconds while typing."""
    a = _running(attempt)
    questions = {q.public_id: q for q in a.exam.questions.all()}
    rows = {}
    for item in answers:
        q = questions.get(item["question"])
        if q is None:
            raise BusinessError("That question is not in this exam.")
        written = q.kind == Question.Kind.TEXT
        chosen = [] if written else sorted({c for c in item["chosen"] if c < len(q.options)})
        if q.kind == Question.Kind.SINGLE:
            chosen = chosen[:1]
        rows[q.pk] = Answer(
            academy_id=a.academy_id,
            attempt=a,
            question=q,
            chosen=chosen,
            text=item["text"] if written else "",
            updated_at=timezone.now(),
        )
    Answer.objects.bulk_create(
        rows.values(),
        update_conflicts=True,
        unique_fields=["attempt", "question"],
        update_fields=["chosen", "text", "updated_at"],
    )


@transaction.atomic
def add_file(attempt: Attempt, question_id, upload) -> AnswerFile:
    a = _running(attempt)
    q = a.exam.questions.filter(public_id=question_id, kind=Question.Kind.TEXT).first()
    if q is None:
        raise BusinessError("This question does not take files.")
    answer, _ = Answer.objects.get_or_create(
        attempt=a, question=q, defaults={"academy_id": a.academy_id}
    )
    return files.attach(AnswerFile, upload, owner={"answer": answer})


@transaction.atomic
def remove_file(attempt: Attempt, file_id) -> None:
    AnswerFile.objects.filter(answer__attempt=_running(attempt), public_id=file_id).delete()


# --- marking -------------------------------------------------------------------------
@transaction.atomic
def submit(attempt: Attempt) -> Attempt:
    """Finish the exam. Choices are marked now; written answers wait for a trainer."""
    a = Attempt.objects.select_for_update(of=("self",)).select_related("exam").get(pk=attempt.pk)
    if a.status != S.STARTED:
        return a
    given = {x.question_id: x for x in a.answers.prefetch_related("files")}
    rows = []
    for q in a.exam.questions.all():
        x = given.get(q.pk) or Answer(academy_id=a.academy_id, attempt=a, question=q)
        x.marks = _mark(q, x)
        rows.append(x)
    Answer.objects.bulk_create([x for x in rows if x.pk is None])
    Answer.objects.bulk_update([x for x in rows if x.pk], ["marks"])
    a.submitted_at = min(timezone.now(), a.ends_at)
    _finish(a, [x.marks for x in rows])
    a.save()
    return a


def _mark(q: Question, x: Answer) -> Decimal | None:
    if q.kind == Question.Kind.TEXT:
        answered = has_text(x.text) or (x.pk and x.files.all())
        return None if answered else Decimal(0)
    if not x.chosen:
        return Decimal(0)
    return q.marks if set(x.chosen) == set(q.correct) else -q.negative_marks


def _finish(a: Attempt, marks: list[Decimal | None]) -> None:
    if None in marks:
        a.status, a.score = S.SUBMITTED, None
    else:
        a.status, a.score, a.marked_at = S.MARKED, max(sum(marks), Decimal(0)), timezone.now()


def submit_overdue(**where) -> None:
    """Hand in exams whose time ran out, for example when the student closed the page."""
    late = Attempt.objects.filter(
        status=S.STARTED, ends_at__lt=timezone.now() - SPARE, **where
    ).order_by("ends_at")
    for a in late[:100]:
        submit(a)


@transaction.atomic
def mark(attempt: Attempt, *, actor, answers: list[dict]) -> Attempt:
    """Marks for written answers. The result is out when every one has been marked."""
    a = (
        Attempt.objects.select_for_update(of=("self",))
        .select_related("exam", "academy")
        .get(pk=attempt.pk)
    )
    if a.status not in (S.SUBMITTED, S.MARKED):
        raise BusinessError("This exam has not been submitted.")
    before = audit.snapshot(a, ["status", "score"])
    rows = {x.question.public_id: x for x in a.answers.select_related("question")}
    for item in answers:
        x = rows.get(item["question"])
        if x is None or x.question.kind != Question.Kind.TEXT:
            raise BusinessError("Only written answers are marked by hand.")
        if not 0 <= item["marks"] <= x.question.marks:
            raise BusinessError(f"Give between 0 and {x.question.marks} marks.")
        x.marks, x.comment = item["marks"], item["comment"]
    Answer.objects.bulk_update(rows.values(), ["marks", "comment"])
    _finish(a, [x.marks for x in rows.values()])
    a.marked_by = actor
    a.save()
    after = audit.snapshot(a, ["status", "score"])
    audit.record("exam.marked", a, actor=actor, academy=a.academy, before=before, after=after)
    return a
