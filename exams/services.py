import threading
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import connections, transaction
from django.db.models import Sum
from django.utils import timezone

from common import audit
from common.background import run_in_background
from common.context import tenant_context
from common.exceptions import BusinessError
from common.richtext import has_text
from courses import files
from courses.models import Course
from courses.services import MAX_ITEMS
from enrollments.models import Enrollment
from exams import selectors
from exams.models import (
    REATTEND_COOLDOWN_DAYS,
    Answer,
    AnswerFile,
    Attempt,
    Exam,
    ExamActivity,
    Question,
)
from notifications import events

START_WINDOW = timedelta(minutes=30)  # missing of exam: 30 minutes after start time
REMINDER_LEAD = timedelta(minutes=10)  # send reminder email 10 minutes before exam
SPARE = timedelta(seconds=30)  # for a slow network when time runs out
S = Attempt.Status


def _record_activity(
    exam: Exam,
    enrollment: Enrollment,
    *,
    action: str,
    attempt: Attempt | None = None,
    actor=None,
    note: str = "",
    details: dict | None = None,
) -> ExamActivity:
    clean_details = {k: audit._jsonable(v) for k, v in (details or {}).items()}
    return ExamActivity.objects.create(
        academy_id=exam.academy_id,
        exam=exam,
        enrollment=enrollment,
        attempt=attempt,
        actor=actor,
        action=action,
        note=(note or "")[:500],
        details=clean_details,
    )


def _schedule_details(attempt: Attempt) -> dict:
    return {
        "wanted_at": attempt.wanted_at,
        "opens_at": attempt.opens_at,
        "closes_at": attempt.closes_at,
        "is_reschedule": attempt.is_reschedule,
        "is_reattend": attempt.is_reattend,
    }


def _run_later(delay_seconds: float, fn, *args) -> None:
    """Schedule a one-shot callback on a daemon thread when running without Celery Beat."""

    def _target() -> None:
        try:
            fn(*args)
        finally:
            connections.close_all()

    timer = threading.Timer(max(0.0, delay_seconds), _target)
    timer.daemon = True
    timer.start()


def _schedule_attempt_jobs(attempt: Attempt, *, immediate_reminder: bool) -> None:
    from exams.tasks import send_exam_reminder

    if immediate_reminder:
        events.exam_starts_soon(attempt)
        transaction.on_commit(lambda aid=attempt.pk: run_in_background(send_exam_reminder, aid))
    if not settings.BACKGROUND_THREADS:
        return
    now = timezone.now()
    if not immediate_reminder and attempt.opens_at and attempt.reminder_sent_at is None:
        reminder_delay = (attempt.opens_at - REMINDER_LEAD - now).total_seconds()
        transaction.on_commit(
            lambda aid=attempt.pk, d=reminder_delay: _run_later(d, queue_exam_reminder, aid)
        )
    if attempt.closes_at:
        miss_delay = (attempt.closes_at + timedelta(seconds=1) - now).total_seconds()
        transaction.on_commit(
            lambda aid=attempt.pk, d=miss_delay: _run_later(d, mark_missed_attempt, aid)
        )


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
    audit.record(
        "exam.created",
        exam,
        actor=actor,
        academy=exam.academy,
        after=audit.snapshot(
            exam, ["title", "duration_minutes", "pass_percentage", "max_attempts", "needs_approval"]
        ),
    )
    return exam


@transaction.atomic
def update_exam(exam: Exam, *, actor=None, lessons: list | None = None, **data) -> Exam:
    fields = ["title", "duration_minutes", "pass_percentage", "max_attempts", "needs_approval"]
    before = audit.snapshot(exam, fields)
    for key, value in data.items():
        setattr(exam, key, value)
    exam.save()
    if lessons is not None:
        _check_lessons(exam.course, lessons)
        exam.lessons.set(lessons)
    after = audit.snapshot(exam, fields)
    if before != after or lessons is not None:
        audit.record(
            "exam.updated", exam, actor=actor, academy=exam.academy, before=before, after=after
        )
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


def remove_question(question: Question, *, actor=None) -> None:
    check_can_change_questions(question.exam)
    if question.exam.is_published and question.exam.questions.count() == 1:
        raise BusinessError("Unpublish the exam before removing its last question.")
    audit.record("question.deleted", question, actor=actor, academy=question.exam.academy)
    question.delete()


# --- taking it -----------------------------------------------------------------------
def _lock(enrollment: Enrollment) -> None:
    """One change to a student's exams at a time, so two taps cannot use two attempts."""
    Enrollment.objects.select_for_update().get(pk=enrollment.pk)


def _has_unresolved_miss(exam: Exam, enrollment: Enrollment) -> bool:
    last_taken_id = (
        Attempt.objects.filter(exam=exam, enrollment=enrollment, status__in=Attempt.TAKEN)
        .order_by("-id")
        .values_list("id", flat=True)
        .first()
    )
    missed = Attempt.objects.filter(exam=exam, enrollment=enrollment, status=S.MISSED)
    if last_taken_id is not None:
        missed = missed.filter(id__gt=last_taken_id)
    return missed.exists()


def _has_attended(exam: Exam, enrollment: Enrollment) -> bool:
    return Attempt.objects.filter(
        exam=exam, enrollment=enrollment, status__in=(S.SUBMITTED, S.MARKED)
    ).exists()


def _expire_waiting_if_missed(waiting: Attempt | None, now) -> Attempt | None:
    if waiting and waiting.status == S.APPROVED and waiting.closes_at and now > waiting.closes_at:
        waiting.status = S.MISSED
        waiting.missed_at = waiting.missed_at or now
        waiting.save(update_fields=["status", "missed_at", "updated_at"])
        _record_activity(
            waiting.exam,
            waiting.enrollment,
            action=ExamActivity.Action.MISSED,
            attempt=waiting,
            details={
                "opens_at": waiting.opens_at,
                "closes_at": waiting.closes_at,
                "missed_at": waiting.missed_at,
            },
        )
        audit.record(
            "exam.missed",
            waiting,
            academy=waiting.academy,
            after={"status": S.MISSED, "missed_at": waiting.missed_at},
        )
        return None
    return waiting


@transaction.atomic
def request_time(exam: Exam, enrollment: Enrollment, *, wanted_at, note: str) -> Attempt:
    _lock(enrollment)
    now = timezone.now()
    if wanted_at <= now:
        raise BusinessError("Choose a time in the future.")
    info = selectors.status(exam, enrollment)
    if not info["can_request"]:
        raise BusinessError("You cannot ask for a time now.")

    waiting = Attempt.objects.filter(
        exam=exam, enrollment=enrollment, status__in=Attempt.WAITING
    ).first()
    waiting = _expire_waiting_if_missed(waiting, now)

    is_reschedule = _has_unresolved_miss(exam, enrollment)
    is_reattend = _has_attended(exam, enrollment)
    attempt = waiting or Attempt(academy_id=exam.academy_id, exam=exam, enrollment=enrollment)
    attempt.wanted_at = wanted_at
    attempt.note = note
    attempt.is_reschedule = is_reschedule
    attempt.is_reattend = attempt.is_reattend or is_reattend
    if is_reschedule:
        attempt.rescheduled_at = now
        attempt.reschedule_count = (attempt.reschedule_count or 0) + 1
    attempt.reply = ""
    attempt.decided_by = None
    attempt.reminder_sent_at = None

    if is_reschedule:
        attempt.status = S.REQUESTED
        attempt.opens_at = None
        attempt.closes_at = None
        attempt.save()
        _record_activity(
            exam,
            enrollment,
            action=ExamActivity.Action.RESCHEDULE_REQUESTED,
            attempt=attempt,
            actor=enrollment.student.user,
            note=note,
            details=_schedule_details(attempt),
        )
        audit.record(
            "exam.reschedule_requested",
            attempt,
            actor=enrollment.student.user,
            academy=exam.academy,
            reason=note,
        )
        events.exam_time_requested(attempt)
        return attempt

    attempt.status = S.APPROVED
    attempt.opens_at = wanted_at
    attempt.closes_at = wanted_at + START_WINDOW
    immediate_reminder = attempt.opens_at - REMINDER_LEAD <= now < attempt.closes_at
    if immediate_reminder:
        attempt.reminder_sent_at = now
    attempt.save()
    _record_activity(
        exam,
        enrollment,
        action=(
            ExamActivity.Action.REATTEND_SCHEDULED
            if is_reattend
            else ExamActivity.Action.AUTO_APPROVED
        ),
        attempt=attempt,
        actor=enrollment.student.user,
        note=note,
        details=_schedule_details(attempt),
    )
    if immediate_reminder:
        _record_activity(
            exam,
            enrollment,
            action=ExamActivity.Action.REMINDER_SENT,
            attempt=attempt,
            details={"opens_at": attempt.opens_at},
        )
    audit.record(
        "exam.request_auto_approved",
        attempt,
        actor=enrollment.student.user,
        academy=exam.academy,
    )
    events.exam_time_booked(attempt, email=not immediate_reminder)
    _schedule_attempt_jobs(attempt, immediate_reminder=immediate_reminder)
    return attempt


@transaction.atomic
def reschedule(exam: Exam, enrollment: Enrollment, *, wanted_at, note: str = "") -> Attempt:
    """Student reschedules a requested, scheduled, ready, declined or missed exam."""
    _lock(enrollment)
    now = timezone.now()
    if wanted_at <= now:
        raise BusinessError("Choose a time in the future.")
    info = selectors.status(exam, enrollment)
    if not info["can_reschedule"]:
        raise BusinessError("You cannot reschedule this exam now.")

    waiting = Attempt.objects.filter(
        exam=exam, enrollment=enrollment, status__in=Attempt.WAITING
    ).first()
    prev = waiting or info["attempt"]
    previous = {
        "previous_status": prev.status if prev else "",
        "previous_wanted_at": prev.wanted_at if prev else None,
        "previous_opens_at": prev.opens_at if prev else None,
        "previous_closes_at": prev.closes_at if prev else None,
    }
    waiting = _expire_waiting_if_missed(waiting, now)

    is_reattend = _has_attended(exam, enrollment)
    attempt = waiting or Attempt(academy_id=exam.academy_id, exam=exam, enrollment=enrollment)
    attempt.wanted_at = wanted_at
    attempt.note = note
    attempt.is_reschedule = True
    attempt.is_reattend = attempt.is_reattend or is_reattend
    attempt.rescheduled_at = now
    attempt.reschedule_count = (attempt.reschedule_count or 0) + 1
    attempt.status = S.REQUESTED
    attempt.opens_at = None
    attempt.closes_at = None
    attempt.reply = ""
    attempt.decided_by = None
    attempt.reminder_sent_at = None
    attempt.save()

    _record_activity(
        exam,
        enrollment,
        action=ExamActivity.Action.RESCHEDULE_REQUESTED,
        attempt=attempt,
        actor=enrollment.student.user,
        note=note,
        details={
            **previous,
            **_schedule_details(attempt),
            "reschedule_count": attempt.reschedule_count,
        },
    )
    audit.record(
        "exam.reschedule_requested",
        attempt,
        actor=enrollment.student.user,
        academy=exam.academy,
        before={"status": previous["previous_status"], "opens_at": previous["previous_opens_at"]},
        after={"status": attempt.status, "wanted_at": attempt.wanted_at},
        reason=note,
    )
    events.exam_time_requested(attempt)
    return attempt


@transaction.atomic
def reschedule_attempt(attempt: Attempt, *, actor, opens_at, reply: str = "") -> Attempt:
    """Trainer or staff directly reschedules a pending, scheduled or missed attempt."""
    from exams.tasks import send_reschedule_decision_email

    a = (
        Attempt.objects.select_for_update(of=("self",))
        .select_related("academy", "exam", "enrollment__student__user")
        .get(pk=attempt.pk)
    )
    if a.status in Attempt.TAKEN:
        raise BusinessError("This exam has already been started.")
    if a.status == S.MISSED and (
        Attempt.objects.filter(
            exam=a.exam, enrollment=a.enrollment, status__in=(*Attempt.WAITING, S.STARTED)
        )
        .exclude(pk=a.pk)
        .exists()
    ):
        raise BusinessError("A newer attempt is already active for this exam.")

    now = timezone.now()
    closes_at = opens_at + START_WINDOW
    if closes_at <= now:
        raise BusinessError("That time has passed. Choose a later one.")

    before = audit.snapshot(a, ["status", "opens_at", "closes_at"])
    immediate_reminder = opens_at - REMINDER_LEAD <= now < closes_at
    a.status = S.APPROVED
    a.is_reschedule = True
    a.wanted_at = a.wanted_at or opens_at
    a.opens_at = opens_at
    a.closes_at = closes_at
    a.reply = reply
    a.decided_by = actor
    a.rescheduled_at = now
    a.reschedule_count = (a.reschedule_count or 0) + 1
    a.reminder_sent_at = now if immediate_reminder else None
    a.save()

    _record_activity(
        a.exam,
        a.enrollment,
        action=ExamActivity.Action.RESCHEDULED,
        attempt=a,
        actor=actor,
        note=reply,
        details={
            "previous_status": before["status"],
            "previous_opens_at": before["opens_at"],
            **_schedule_details(a),
            "reschedule_count": a.reschedule_count,
        },
    )
    if immediate_reminder:
        _record_activity(
            a.exam,
            a.enrollment,
            action=ExamActivity.Action.REMINDER_SENT,
            attempt=a,
            details={"opens_at": a.opens_at},
        )
    after = audit.snapshot(a, ["status", "opens_at", "closes_at"])
    audit.record(
        "exam.rescheduled",
        a,
        actor=actor,
        academy=a.academy,
        before=before,
        after=after,
        reason=reply,
    )
    events.exam_time_decided(a)
    _schedule_attempt_jobs(a, immediate_reminder=immediate_reminder)
    transaction.on_commit(lambda aid=a.pk: run_in_background(send_reschedule_decision_email, aid))
    return a


@transaction.atomic
def cancel_request(exam: Exam, enrollment: Enrollment) -> None:
    _lock(enrollment)
    now = timezone.now()
    waiting = Attempt.objects.filter(
        exam=exam, enrollment=enrollment, status__in=Attempt.WAITING
    ).first()
    if waiting is None:
        if _has_unresolved_miss(exam, enrollment):
            raise BusinessError("You missed this exam. Request a reschedule instead.")
        return
    if waiting.status == S.APPROVED and now >= waiting.opens_at:
        if now > waiting.closes_at:
            _expire_waiting_if_missed(waiting, now)
            raise BusinessError("You missed this exam. Request a reschedule instead.")
        raise BusinessError("This exam is already open to start.")
    _record_activity(
        exam,
        enrollment,
        action=ExamActivity.Action.CANCELLED,
        attempt=None,
        actor=enrollment.student.user,
        details={"previous_status": waiting.status, **_schedule_details(waiting)},
    )
    audit.record(
        "exam.request_cancelled",
        waiting,
        actor=enrollment.student.user,
        academy=exam.academy,
    )
    waiting.delete()


@transaction.atomic
def decide_request(attempt: Attempt, *, actor, approve: bool, opens_at, reply: str) -> Attempt:
    from exams.tasks import send_reschedule_decision_email

    a = (
        Attempt.objects.select_for_update(of=("self",))
        .select_related("academy", "exam", "enrollment")
        .get(pk=attempt.pk)
    )
    if a.status not in Attempt.WAITING:
        raise BusinessError("This exam has already been started.")
    now = timezone.now()
    immediate_reminder = False
    if approve:
        a.opens_at = opens_at or a.wanted_at
        a.closes_at = a.opens_at + START_WINDOW
        if a.closes_at <= now:
            raise BusinessError("That time has passed. Choose a later one.")
        immediate_reminder = a.opens_at - REMINDER_LEAD <= now < a.closes_at
        a.reminder_sent_at = now if immediate_reminder else None
    a.status = S.APPROVED if approve else S.DECLINED
    a.reply, a.decided_by = reply, actor
    a.save()
    action = "exam.request_approved" if approve else "exam.request_declined"
    _record_activity(
        a.exam,
        a.enrollment,
        action=ExamActivity.Action.APPROVED if approve else ExamActivity.Action.DECLINED,
        attempt=a,
        actor=actor,
        note=reply,
        details=_schedule_details(a),
    )
    if approve and immediate_reminder:
        _record_activity(
            a.exam,
            a.enrollment,
            action=ExamActivity.Action.REMINDER_SENT,
            attempt=a,
            details={"opens_at": a.opens_at},
        )
    audit.record(action, a, actor=actor, academy=a.academy, reason=reply)
    events.exam_time_decided(a)
    if approve:
        _schedule_attempt_jobs(a, immediate_reminder=immediate_reminder)
    transaction.on_commit(lambda aid=a.pk: run_in_background(send_reschedule_decision_email, aid))
    return a


def _begin_attempt(
    exam: Exam,
    enrollment: Enrollment,
    *,
    waiting: Attempt | None = None,
    is_reattend: bool = False,
    note: str = "",
) -> Attempt:
    total = exam.questions.aggregate(v=Sum("marks"))["v"]
    if total is None:
        raise BusinessError("This exam has no questions yet.")
    now = timezone.now()
    a = waiting or Attempt(academy_id=exam.academy_id, exam=exam, enrollment=enrollment)
    a.status = S.STARTED
    a.started_at = now
    a.max_score = total
    a.ends_at = now + timedelta(minutes=exam.duration_minutes)
    a.is_reattend = a.is_reattend or is_reattend
    a.save()
    _record_activity(
        exam,
        enrollment,
        action=(
            ExamActivity.Action.REATTEND_STARTED if a.is_reattend else ExamActivity.Action.STARTED
        ),
        attempt=a,
        actor=enrollment.student.user,
        note=note,
        details={"started_at": a.started_at, "ends_at": a.ends_at, "is_reattend": a.is_reattend},
    )
    audit.record(
        "exam.reattend_started" if a.is_reattend else "exam.started",
        a,
        actor=enrollment.student.user,
        academy=exam.academy,
    )
    if settings.BACKGROUND_THREADS:
        delay = (a.ends_at + SPARE + timedelta(seconds=1) - now).total_seconds()
        transaction.on_commit(
            lambda aid=a.pk, acad=a.academy_id, d=delay: _run_later(
                d, lambda: submit(Attempt(pk=aid, academy_id=acad))
            )
        )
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
    if info["state"] == "cooldown":
        raise BusinessError(
            f"Reattend is available only after {REATTEND_COOLDOWN_DAYS} days "
            "from your previous attempt."
        )
    if not info["can_start"]:
        raise BusinessError("You cannot start this exam now.")
    waiting = Attempt.objects.filter(
        exam=exam, enrollment=enrollment, status__in=Attempt.WAITING
    ).first()
    is_reattend = _has_attended(exam, enrollment)
    return _begin_attempt(exam, enrollment, waiting=waiting, is_reattend=is_reattend)


@transaction.atomic
def reattend(exam: Exam, enrollment: Enrollment, *, wanted_at=None, note: str = "") -> Attempt:
    """Reattend an already-attended exam once the 3-day cooldown has elapsed."""
    _lock(enrollment)
    info = selectors.status(exam, enrollment)
    if info["state"] == "in_progress":
        raise BusinessError("Finish your current attempt first.")
    if not info["can_reattend"]:
        if info["reattend_available_at"] and timezone.now() < info["reattend_available_at"]:
            raise BusinessError(
                f"Reattend is available only after {REATTEND_COOLDOWN_DAYS} days "
                "from your previous attempt."
            )
        raise BusinessError("You cannot reattend this exam now.")

    if exam.needs_approval:
        now = timezone.now()
        if wanted_at is None:
            raise BusinessError("Choose a time to reattend.")
        if wanted_at <= now:
            raise BusinessError("Choose a time in the future.")
        attempt = Attempt(
            academy_id=exam.academy_id,
            exam=exam,
            enrollment=enrollment,
            status=S.APPROVED,
            wanted_at=wanted_at,
            note=note,
            is_reattend=True,
            opens_at=wanted_at,
            closes_at=wanted_at + START_WINDOW,
        )
        immediate_reminder = attempt.opens_at - REMINDER_LEAD <= now < attempt.closes_at
        if immediate_reminder:
            attempt.reminder_sent_at = now
        attempt.save()
        _record_activity(
            exam,
            enrollment,
            action=ExamActivity.Action.REATTEND_SCHEDULED,
            attempt=attempt,
            actor=enrollment.student.user,
            note=note,
            details=_schedule_details(attempt),
        )
        if immediate_reminder:
            _record_activity(
                exam,
                enrollment,
                action=ExamActivity.Action.REMINDER_SENT,
                attempt=attempt,
                details={"opens_at": attempt.opens_at},
            )
        audit.record(
            "exam.reattend_scheduled",
            attempt,
            actor=enrollment.student.user,
            academy=exam.academy,
        )
        events.exam_time_booked(attempt, email=not immediate_reminder)
        _schedule_attempt_jobs(attempt, immediate_reminder=immediate_reminder)
        return attempt

    return _begin_attempt(exam, enrollment, is_reattend=True, note=note)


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
def submit(attempt: Attempt) -> Attempt:
    """Finish the exam. Choices are marked now; written answers wait for a trainer."""
    with tenant_context(attempt.academy_id):
        return _submit_in_tenant(attempt.pk)


@transaction.atomic
def _submit_in_tenant(attempt_id: int) -> Attempt:
    from exams.tasks import send_after_exam_email

    a = (
        Attempt.objects.all_tenants()
        .select_for_update(of=("self",))
        .select_related("exam", "academy", "enrollment__student__user")
        .get(pk=attempt_id)
    )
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
    now = timezone.now()
    auto_submitted = now > a.ends_at
    a.submitted_at = min(now, a.ends_at)
    _finish(a, [x.marks for x in rows])
    a.after_email_sent_at = now
    a.save()
    _record_activity(
        a.exam,
        a.enrollment,
        action=ExamActivity.Action.SUBMITTED,
        attempt=a,
        actor=None if auto_submitted else a.enrollment.student.user,
        details={"submitted_at": a.submitted_at, "auto_submitted": auto_submitted},
    )
    audit.record(
        "exam.submitted",
        a,
        actor=None if auto_submitted else a.enrollment.student.user,
        academy=a.academy,
        after={
            "status": a.status,
            "submitted_at": a.submitted_at,
            "auto_submitted": auto_submitted,
        },
    )
    if a.status == S.MARKED:
        _record_activity(
            a.exam,
            a.enrollment,
            action=ExamActivity.Action.MARKED,
            attempt=a,
            details={
                "score": a.score,
                "max_score": a.max_score,
                "percent": a.percent,
                "passed": a.passed,
            },
        )
        audit.record(
            "exam.marked",
            a,
            academy=a.academy,
            after={"status": a.status, "score": a.score},
        )
    events.exam_submitted(a)
    transaction.on_commit(lambda aid=a.pk: run_in_background(send_after_exam_email, aid))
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


def submit_overdue(*, all_tenants: bool = False, **where) -> int:
    """Hand in exams whose time ran out, for example when the student closed the page."""
    manager = Attempt.objects.all_tenants() if all_tenants else Attempt.objects
    late = manager.filter(status=S.STARTED, ends_at__lt=timezone.now() - SPARE, **where).order_by(
        "ends_at"
    )
    count = 0
    for a in late[:100]:
        submit(a)
        count += 1
    return count


@transaction.atomic
def mark_missed_attempt(attempt_id: int) -> bool:
    from exams.tasks import send_missed_exam_email

    now = timezone.now()
    a = (
        Attempt.objects.all_tenants()
        .select_for_update(of=("self",), skip_locked=True)
        .select_related("exam", "enrollment", "academy")
        .filter(pk=attempt_id, status=S.APPROVED, closes_at__lt=now)
        .first()
    )
    if a is None:
        return False
    a.status = S.MISSED
    a.missed_at = a.missed_at or now
    a.after_email_sent_at = now
    a.save(update_fields=["status", "missed_at", "after_email_sent_at", "updated_at"])
    _record_activity(
        a.exam,
        a.enrollment,
        action=ExamActivity.Action.MISSED,
        attempt=a,
        details={"opens_at": a.opens_at, "closes_at": a.closes_at, "missed_at": a.missed_at},
    )
    audit.record(
        "exam.missed",
        a,
        academy=a.academy,
        after={"status": S.MISSED, "missed_at": a.missed_at},
    )
    events.exam_missed(a)
    transaction.on_commit(lambda aid=a.pk: run_in_background(send_missed_exam_email, aid))
    return True


def mark_missed_attempts(*, all_tenants: bool = False, **where) -> int:
    """Mark scheduled attempts whose 30-minute start window passed as missed."""
    now = timezone.now()
    manager = Attempt.objects.all_tenants() if all_tenants else Attempt.objects
    expired_ids = list(
        manager.filter(status=S.APPROVED, closes_at__lt=now, **where)
        .order_by("closes_at")
        .values_list("id", flat=True)[:100]
    )
    return sum(1 for attempt_id in expired_ids if mark_missed_attempt(attempt_id))


@transaction.atomic
def queue_exam_reminder(attempt_id: int) -> bool:
    from exams.tasks import send_exam_reminder

    now = timezone.now()
    a = (
        Attempt.objects.all_tenants()
        .select_for_update(of=("self",), skip_locked=True)
        .select_related("exam", "enrollment")
        .filter(
            pk=attempt_id,
            status=S.APPROVED,
            reminder_sent_at__isnull=True,
            opens_at__isnull=False,
            opens_at__lte=now + REMINDER_LEAD,
            closes_at__gt=now,
        )
        .first()
    )
    if a is None:
        return False
    a.reminder_sent_at = now
    a.save(update_fields=["reminder_sent_at", "updated_at"])
    _record_activity(
        a.exam,
        a.enrollment,
        action=ExamActivity.Action.REMINDER_SENT,
        attempt=a,
        details={"opens_at": a.opens_at},
    )
    events.exam_starts_soon(a)
    transaction.on_commit(lambda aid=a.pk: run_in_background(send_exam_reminder, aid))
    return True


def send_due_reminders(*, all_tenants: bool = False, **where) -> int:
    """Send 10-minute-before reminder emails for upcoming scheduled attempts."""
    now = timezone.now()
    manager = Attempt.objects.all_tenants() if all_tenants else Attempt.objects
    due_ids = list(
        manager.filter(
            status=S.APPROVED,
            reminder_sent_at__isnull=True,
            opens_at__isnull=False,
            opens_at__lte=now + REMINDER_LEAD,
            closes_at__gt=now,
            **where,
        )
        .order_by("opens_at")
        .values_list("id", flat=True)[:100]
    )
    return sum(1 for attempt_id in due_ids if queue_exam_reminder(attempt_id))


@transaction.atomic
def mark(attempt: Attempt, *, actor, answers: list[dict]) -> Attempt:
    """Marks for written answers. The result is out when every one has been marked."""
    from exams.tasks import send_after_exam_email

    a = (
        Attempt.objects.select_for_update(of=("self",))
        .select_related("exam", "academy", "enrollment")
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
    _record_activity(
        a.exam,
        a.enrollment,
        action=ExamActivity.Action.MARKED,
        attempt=a,
        actor=actor,
        details={
            "score": a.score,
            "max_score": a.max_score,
            "percent": a.percent,
            "passed": a.passed,
        },
    )
    audit.record("exam.marked", a, actor=actor, academy=a.academy, before=before, after=after)
    if a.status == S.MARKED and before["status"] == S.SUBMITTED:
        events.exam_marked(a)
        transaction.on_commit(lambda aid=a.pk: run_in_background(send_after_exam_email, aid))
    return a
