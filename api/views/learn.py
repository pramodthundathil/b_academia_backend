"""What a student sees: their own courses, and the topics inside them."""

from django.conf import settings
from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from api.pagination import DefaultPagination
from api.permissions import ANY_MEMBER
from api.serializers import (
    EnrollmentSerializer,
    MaterialSerializer,
    MyPaymentSerializer,
    PaymentProofInput,
    ProgressSerializer,
    ReadingInput,
    StudentConfirmInput,
    StudentPayInput,
    WatchInput,
    course_image_link,
)
from api.views.courses import topic_detail
from common.exceptions import BusinessError
from courses import selectors
from courses.models import Material, Topic
from enrollments import payments as student_payments
from enrollments.models import Enrollment, SubjectAccess
from enrollments.selectors import has_subject_access, open_enrollment, payments_by, usable
from progress import selectors as progress
from progress.models import MaterialProgress
from progress.services import mark_opened, record_reading, record_watched


class MyCoursesView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request):
        mine = (
            Enrollment.objects.filter(student=request.membership)
            .exclude(course__status="draft")
            .select_related("student__user", "course__image", "plan", "academy")
            .prefetch_related("subject_accesses__subject", "subject_accesses__plan")
            # Said again because counting progress drops the usual order, which pages need.
            .order_by("-created_at", "-id")
        )
        if "usable" in request.query_params:
            mine = usable(mine)
        if text := request.query_params.get("search", "").strip()[:100]:
            mine = mine.filter(course__title__icontains=text)
        pages = DefaultPagination()
        page = pages.paginate_queryset(progress.with_progress(mine), request, view=self)
        course_ids = [e.course_id for e in page if e.course_id is not None]
        totals = progress.required_counts(course_ids)
        subject_totals = progress.required_counts_by_subject(course_ids)
        rows = [
            {
                **EnrollmentSerializer(e).data,
                "description": e.course.description if e.course else "",
                "image": course_image_link(e.course, request.membership),
                "percent": progress.percent(
                    e.done, progress.required_total(e, totals, subject_totals)
                ),
                "last_active": e.last_active,
            }
            for e in page
        ]
        return pages.get_paginated_response(rows)


class MyPaymentsView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request):
        pages = DefaultPagination()
        page = pages.paginate_queryset(payments_by(request.membership), request, view=self)
        return pages.get_paginated_response(MyPaymentSerializer(page, many=True).data)


def open_course(request, course_id) -> Enrollment:
    enrollment = open_enrollment(request.membership, course_id)
    if enrollment is None:
        raise PermissionDenied("You do not have access to this course now. Ask your academy.")
    return enrollment


def check_subject_access(enrollment: Enrollment, subject_id: int) -> None:
    if not has_subject_access(enrollment, subject_id):
        raise PermissionDenied("Payment is required to access this subject.", "payment_required")


def _check_unlocked(enrollment: Enrollment, topic_id) -> None:
    lesson, _ = progress.find_topic(progress.course_tree(enrollment.course, enrollment), topic_id)
    if lesson is None:
        raise PermissionDenied("This topic is not open now.")
    if lesson["state"] == "locked":
        raise PermissionDenied(
            f"Finish {lesson['locked_by']} first to open {lesson['title']}.", "lesson_locked"
        )


class MyCourseView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request, course_id):
        enrollment = open_course(request, course_id)
        course = enrollment.course
        tree = progress.course_tree(course, enrollment)
        open_topic_ids = [
            t["id"]
            for s in tree["subjects"]
            if s.get("has_access", True)
            for lesson in s["lessons"]
            if lesson["state"] != "locked"
            for t in lesson["topics"]
        ]
        items = (
            selectors.published_materials(course=course)
            .filter(Q(topic__isnull=True) | Q(topic__public_id__in=open_topic_ids))
            .exclude(kind=Material.Kind.RECORDING)
            .order_by("created_at", "id")[:500]
        )
        context = {"membership": request.membership}
        return Response(
            {
                "enrollment_id": enrollment.public_id,
                "title": course.title,
                "description": course.description,
                "image": course_image_link(course, request.membership),
                "access_expires_at": enrollment.access_expires_at,
                **tree,
                "materials": MaterialSerializer(items, many=True, context=context).data,
            }
        )


def reading(row: MaterialProgress) -> dict:
    return {
        "percent": row.percent,
        "position": row.position,
        "completed": row.completed_at is not None,
        "reading_seconds": row.reading_seconds,
        "bookmarked": row.bookmarked,
    }


class MyTopicView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request, course_id, topic_id):
        enrollment = open_course(request, course_id)
        mine = Topic.objects.filter(lesson__subject__course=enrollment.course).select_related(
            "lesson__subject"
        )
        topic = get_object_or_404(mine, public_id=topic_id)
        check_subject_access(enrollment, topic.lesson.subject_id)
        _check_unlocked(enrollment, topic.public_id)
        data = topic_detail(topic, request.membership, selectors.published_materials)
        seen = {
            str(row.material.public_id): {"ranges": row.ranges, **reading(row)}
            for row in MaterialProgress.objects.filter(
                enrollment=enrollment, material__topic=topic
            ).select_related("material")
        }
        for item in data["materials"]:
            item["progress"] = seen.get(item["id"])
        return Response(data)


class MyHistoryView(APIView):
    required = {"get": ANY_MEMBER}

    def get(self, request, course_id):
        pages = DefaultPagination()
        rows = progress.history(open_course(request, course_id))
        page = pages.paginate_queryset(rows, request, view=self)
        return pages.get_paginated_response(ProgressSerializer(page, many=True).data)


def _open_material(request, material_id) -> tuple[Enrollment, Material]:
    found = selectors.published_materials().select_related("topic__lesson__subject")
    material = get_object_or_404(found, public_id=material_id)
    enrollment = open_course(request, material.course.public_id)
    if material.topic:
        check_subject_access(enrollment, material.topic.lesson.subject_id)
        _check_unlocked(enrollment, material.topic.public_id)
    return enrollment, material


class MyMaterialView(APIView):
    """One file, with a new link to it."""

    required = {"get": ANY_MEMBER}

    def get(self, request, material_id):
        enrollment, material = _open_material(request, material_id)
        row = MaterialProgress.objects.filter(enrollment=enrollment, material=material).first()
        context = {"membership": request.membership}
        return Response(
            {
                **MaterialSerializer(material, context=context).data,
                "progress": {"ranges": row.ranges, **reading(row)} if row else None,
                # Our book reader, for inside the mobile app.
                "app_url": f"{settings.WEB_URL}/app/books/{material.public_id}",
            }
        )


class OpenedView(APIView):
    required = {"post": ANY_MEMBER}

    def post(self, request, material_id):
        row = mark_opened(*_open_material(request, material_id))
        return Response({"completed": row.completed_at is not None})


class WatchedView(APIView):
    """Reports from the video player, about every ten seconds."""

    required = {"post": ANY_MEMBER}

    def post(self, request, material_id):
        s = WatchInput(data=request.data)
        s.is_valid(raise_exception=True)
        row = record_watched(*_open_material(request, material_id), **s.validated_data)
        return Response({"percent": row.percent, "completed": row.completed_at is not None})


class ReadingView(APIView):
    required = {"post": ANY_MEMBER}

    def post(self, request, material_id):
        s = ReadingInput(data=request.data)
        s.is_valid(raise_exception=True)
        row = record_reading(*_open_material(request, material_id), **s.validated_data)
        return Response(reading(row))


def _my_enrollment(request, enrollment_id) -> Enrollment:
    return get_object_or_404(
        Enrollment.objects.filter(student=request.membership)
        .exclude(course__status="draft")
        .select_related("academy", "course", "plan")
        .prefetch_related("subject_accesses__subject", "subject_accesses__plan"),
        public_id=enrollment_id,
    )


def _resolve_student_target(
    request, enrollment_id, serializer_cls
) -> tuple[Enrollment | SubjectAccess, dict]:
    s = serializer_cls(data=request.data)
    s.is_valid(raise_exception=True)
    data = s.validated_data
    e = _my_enrollment(request, enrollment_id)
    sa_arg = data.get("subject_access")
    sub_arg = data.get("subject")
    if e.access_scope == Enrollment.AccessScope.COURSE:
        if sa_arg is not None or sub_arg is not None:
            raise BusinessError("This enrolment covers the whole course.")
        return e, data
    all_sa = list(e.subject_accesses.all())
    if sa_arg is not None:
        match = next((x for x in all_sa if x.pk == sa_arg.pk), None)
        if match is None:
            raise BusinessError("This subject access does not belong to your enrolment.")
        return match, data
    if sub_arg is not None:
        match = next((x for x in all_sa if x.subject_id == sub_arg.pk), None)
        if match is None:
            raise BusinessError("You are not enrolled in that subject.")
        return match, data
    pending = [x for x in all_sa if x.payment_status == SubjectAccess.PaymentStatus.PENDING]
    if len(pending) == 1:
        return pending[0], data
    if len(all_sa) == 1:
        return all_sa[0], data
    if not pending:
        raise BusinessError("There are no pending subject payments on this enrolment.")
    raise BusinessError("Choose which subject you are paying for.")


class MyEnrollmentPayView(APIView):
    required = {"post": ANY_MEMBER}

    def post(self, request, enrollment_id):
        target, _ = _resolve_student_target(request, enrollment_id, StudentPayInput)
        return Response(student_payments.start(target, actor=request.user))


class MyEnrollmentConfirmView(APIView):
    required = {"post": ANY_MEMBER}

    def post(self, request, enrollment_id):
        target, data = _resolve_student_target(request, enrollment_id, StudentConfirmInput)
        student_payments.confirm(
            target,
            payment_id=data["payment_id"],
            signature=data["signature"],
            actor=request.user,
        )
        return Response({"paid": True})


def _my_subject_access(request, subject_access_id) -> SubjectAccess:
    return get_object_or_404(
        SubjectAccess.objects.filter(enrollment__student=request.membership)
        .exclude(enrollment__course__status="draft")
        .select_related("enrollment__academy", "enrollment__course", "subject", "plan"),
        public_id=subject_access_id,
    )


class MySubjectPayView(APIView):
    required = {"post": ANY_MEMBER}

    def post(self, request, subject_access_id):
        sa = _my_subject_access(request, subject_access_id)
        return Response(student_payments.start(sa, actor=request.user))


class MySubjectConfirmView(APIView):
    required = {"post": ANY_MEMBER}

    def post(self, request, subject_access_id):
        sa = _my_subject_access(request, subject_access_id)
        s = PaymentProofInput(data=request.data)
        s.is_valid(raise_exception=True)
        student_payments.confirm(
            sa,
            payment_id=s.validated_data["payment_id"],
            signature=s.validated_data["signature"],
            actor=request.user,
        )
        return Response({"paid": True})
