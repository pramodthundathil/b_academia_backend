"""Who is told what, and when. Services call these inside their transaction.

Students get an in-app notification and an email. Trainers of the course get both too. Academy
staff who may do the same work see it in the app, and are emailed only when nobody teaches it.
"""

from django.db.models import Exists, OuterRef, Q

from courses.models import CourseTrainer
from live.tasks import format_when
from notifications.models import Notification
from notifications.services import tell
from rbac.models import Membership, Role

Kind = Notification.Kind


def _number(value) -> str:
    return f"{value or 0:.2f}".rstrip("0").rstrip(".") or "0"


def _tell_student(enrollment, **message) -> None:
    tell([enrollment.student], academy_id=enrollment.academy_id, **message)


def staff_for(course, *permissions: str, academy_id: int | None = None) -> list[Membership]:
    """Active members who hold every permission: trainers only for the courses they teach.
    Give `academy_id` when the course may have been deleted."""
    teaching = CourseTrainer.objects.all_tenants().filter(course=course, trainer=OuterRef("pk"))
    found = (
        Membership.objects.all_tenants()
        .filter(academy_id=academy_id or course.academy_id, status=Membership.Status.ACTIVE)
        .filter(user__is_active=True)
        .exclude(role__base_type=Role.BaseType.STUDENT)
        .annotate(teaches=Exists(teaching))
        .filter(Q(teaches=True) | ~Q(role__base_type=Role.BaseType.TRAINER))
        .select_related("user")
    )
    for codename in permissions:
        found = found.filter(role__permissions__codename=codename)
    return list(found)


def _tell_staff(course, permissions: list[str], **message) -> None:
    people = staff_for(course, *permissions)
    trainers = [m for m in people if m.teaches]
    others = [m for m in people if not m.teaches]
    tell(trainers, academy_id=course.academy_id, **message)
    names = ", ".join(m.user.full_name for m in trainers) or "nobody yet"
    message["body"] += f"\n\nTrainer: {names}"  # so the academy knows whom to ask
    tell(others, academy_id=course.academy_id, email=not trainers, **message)


# --- assignments ---------------------------------------------------------------------
def _assignment_link(submission) -> str:
    a = submission.assignment
    return f"/learn/{a.subject.course.public_id}/assignments/{a.public_id}"


def assignment_handed_in(submission, *, again: bool) -> None:
    a, e = submission.assignment, submission.enrollment
    course, name = a.subject.course, e.student.user.full_name
    late = " It was handed in late." if submission.is_late else ""
    _tell_student(
        e,
        kind=Kind.ASSIGNMENT,
        title=f"Assignment submitted: {a.title}",
        body=f"Your work for {course.title} has been handed in.{late} "
        "You will be told when it has been marked.",
        link=_assignment_link(submission),
        button="View assignment",
    )
    _tell_staff(
        course,
        ["assignment.view", "assignment.grade"],
        kind=Kind.ASSIGNMENT,
        title=f"Assignment to mark: {a.title}",
        body=f"{name} handed in {'this again' if again else 'their work'} "
        f"for {course.title}.{late}",
        link=f"/courses/{course.public_id}/submissions/{submission.public_id}",
        button="Mark assignment",
    )


def assignment_marked(submission, *, again: bool) -> None:
    a = submission.assignment
    note = f"\n\nFeedback: {submission.feedback}" if submission.feedback else ""
    _tell_student(
        submission.enrollment,
        kind=Kind.ASSIGNMENT,
        title=f"{'Marks updated' if again else 'Assignment marked'}: {a.title}",
        body=f"You got {_number(submission.marks)} of {a.max_marks} marks "
        f"in {a.subject.course.title}.{note}",
        link=_assignment_link(submission),
        button="View marks",
    )


def assignment_sent_back(submission) -> None:
    a = submission.assignment
    _tell_student(
        submission.enrollment,
        kind=Kind.ASSIGNMENT,
        title=f"Assignment sent back: {a.title}",
        body=f"Your trainer asked you to work on this again for {a.subject.course.title}."
        f"\n\nFeedback: {submission.feedback}",
        link=_assignment_link(submission),
        button="Open assignment",
    )


# --- exams: `exams.tasks` writes the longer emails for reminders, decisions and results -------
def _exam(attempt, title: str, body: str, *, email: bool, button: str = "Open exam") -> None:
    exam = attempt.exam
    _tell_student(
        attempt.enrollment,
        kind=Kind.EXAM,
        title=f"{title}: {exam.title}",
        body=body,
        link=f"/learn/{exam.course.public_id}/exams/{exam.public_id}",
        email=email,
        button=button,
    )


def exam_time_requested(attempt) -> None:
    exam, course = attempt.exam, attempt.exam.course
    wanted = format_when(attempt.wanted_at, attempt.academy)
    note = f"\n\nNote: {attempt.note}" if attempt.note else ""
    _exam(
        attempt,
        "Exam time requested",
        f"You asked to sit this {course.title} exam on {wanted}. "
        "You will be told when it is approved or declined.",
        email=True,
    )
    _tell_staff(
        course,
        ["exam.view", "exam_request.decide"],
        kind=Kind.EXAM,
        title=f"Exam request to approve: {exam.title}",
        body=f"{attempt.enrollment.student.user.full_name} asked to sit this {course.title} exam "
        f"on {wanted}.{note}",
        link=f"/courses/{course.public_id}/exams/{exam.public_id}?view=students",
        button="Answer request",
    )


def exam_time_booked(attempt, *, email: bool) -> None:
    """A first time needs no approval. No email when the "starts soon" one goes out right now."""
    exam, course = attempt.exam, attempt.exam.course
    opens = format_when(attempt.opens_at, attempt.academy)
    _exam(
        attempt,
        "Exam time approved",
        f"Your {course.title} exam is on {opens}. Start within 30 minutes of that time.",
        email=email,
    )
    _tell_staff(
        course,
        ["exam.view", "exam_request.decide"],
        kind=Kind.EXAM,
        title=f"Exam booked: {exam.title}",
        body=f"{attempt.enrollment.student.user.full_name} will sit this {course.title} exam "
        f"on {opens}. It was approved automatically.",
        link=f"/courses/{course.public_id}/exams/{exam.public_id}?view=students",
        button="View exam",
    )


def exam_time_decided(attempt) -> None:
    approved = attempt.status == attempt.Status.APPROVED
    if approved:
        body = f"Your exam is on {format_when(attempt.opens_at, attempt.academy)}."
    else:
        body = "You can ask for another time."
    note = f"\n\nNote: {attempt.reply}" if attempt.reply else ""
    title = "Exam time approved" if approved else "Exam time declined"
    _exam(attempt, title, body + note, email=False)


def exam_starts_soon(attempt) -> None:
    opens = format_when(attempt.opens_at, attempt.academy)
    _exam(attempt, "Exam starts soon", f"Your exam opens at {opens}.", email=False)


def exam_missed(attempt) -> None:
    _exam(
        attempt,
        "Exam missed",
        "You did not start within 30 minutes of the agreed time. You can ask for another time.",
        email=False,
    )


def exam_submitted(attempt) -> None:
    """Handed in by the student, or by us when their time ran out."""
    exam, course = attempt.exam, attempt.exam.course
    to_mark = attempt.status == attempt.Status.SUBMITTED
    if to_mark:
        body = "Your answers have been handed in. You will be told when they have been marked."
        _exam(attempt, "Exam submitted", body, email=False)
    else:
        exam_marked(attempt)
    name = attempt.enrollment.student.user.full_name
    if to_mark:
        title, rest = "Exam to mark", "Written answers are waiting to be marked."
    else:
        title = "Exam submitted"
        rest = (
            f"It was marked automatically: {_number(attempt.score)} of "
            f"{_number(attempt.max_score)} marks ({attempt.percent}%)."
        )
    _tell_staff(
        course,
        ["exam.results_view", "exam.grade"],
        kind=Kind.EXAM,
        title=f"{title}: {exam.title}",
        body=f"{name} submitted this {course.title} exam. {rest}",
        link=f"/courses/{course.public_id}/attempts/{attempt.public_id}",
        button="Mark exam" if to_mark else "View answers",
    )


def exam_marked(attempt) -> None:
    outcome = "passed" if attempt.passed else "not passed"
    _exam(
        attempt,
        "Exam result",
        f"You got {_number(attempt.score)} of {_number(attempt.max_score)} marks "
        f"({attempt.percent}%, {outcome}).",
        email=False,
    )


# --- fees, access and certificates ------------------------------------------------------
def access_changed(enrollment, *, title: str, body: str, link: str = "", button="") -> None:
    course = enrollment.course  # None once the academy has deleted it
    _tell_student(
        enrollment,
        kind=Kind.PAYMENT,
        title=title,
        body=body,
        link=link or (f"/learn/{course.public_id}" if course else "/?all"),
        button=button or "Open course",
    )


def _paper(enrollment, *, title: str, body: str, button: str) -> None:
    _tell_student(
        enrollment,
        kind=Kind.CERTIFICATE,
        title=title,
        body=body,
        link=f"/my-scorecards/{enrollment.public_id}",
        button=button,
    )


def _course_name(enrollment) -> str:
    return enrollment.course.title if enrollment.course else enrollment.course_title


def paper_requested(request) -> None:
    """Only those who can issue it are told, by email too, whoever teaches the course."""
    e = request.enrollment
    what = request.get_kind_display()
    note = f"\n\nNote: {request.note}" if request.note else ""
    tell(
        staff_for(e.course, "scorecard.view", "certificate.issue", academy_id=e.academy_id),
        academy_id=e.academy_id,
        kind=Kind.CERTIFICATE,
        title=f"{what} request to approve: {_course_name(e)}",
        body=f"{e.student.user.full_name} asked for a {what.lower()} for {_course_name(e)}.{note}",
        link=f"/scorecards/{e.public_id}",
        button="Answer request",
    )


def paper_declined(request) -> None:
    e = request.enrollment
    what = request.get_kind_display()
    _paper(
        e,
        title=f"{what} request declined: {_course_name(e)}",
        body=f"{e.academy.name} did not approve your request for a {what.lower()}."
        f"\n\nReason: {request.reply}\n\nYou can ask again later.",
        button="Open score card",
    )


def paper_issued(paper, *, note: str = "") -> None:
    e = paper.enrollment
    what = paper.get_kind_display()
    start = "Congratulations! " if paper.kind == "certificate" else ""
    note = f"\n\nNote: {note}" if note else ""
    _paper(
        e,
        title=f"{what} issued: {paper.course_title}",
        body=f"{start}{e.academy.name} has issued your {what.lower()}. "
        f"You can view, print and download it from your score card page.{note}",
        button=f"Get {what.lower()}",
    )
