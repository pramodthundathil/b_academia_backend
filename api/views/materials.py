from django.core import signing
from django.db import transaction
from django.db.models import F, Q
from django.http import Http404
from django.views.decorators.http import require_safe
from rest_framework import exceptions, serializers
from rest_framework.decorators import action
from rest_framework.parsers import BaseParser, MultiPartParser
from rest_framework.response import Response

from api.permissions import can
from api.serializers import (
    LibraryMaterialSerializer,
    MaterialEdit,
    MaterialInput,
    ReplaceInput,
)
from api.views.base import SummaryMixin, TenantViewSet
from assignments.models import SubmissionFile
from certificates.models import CertificateImage
from common import audit
from common.context import tenant_context
from courses import files, selectors, services
from courses.models import CourseImage, Material, MaterialCover
from enrollments.selectors import may_open, may_see_course
from exams.models import AnswerFile
from hr import inbox
from hr.models import EmployeeDocument, ExpenseReceipt
from ledger.models import BillFile, VoucherFile
from rbac.models import Membership
from rbac.selectors import role_permissions
from talent import selectors as talent
from talent.models import NoticeFile, Resume


class PieceParser(BaseParser):
    """The raw bytes of one piece of a file."""

    media_type = "application/octet-stream"

    def parse(self, stream, media_type=None, parser_context=None) -> bytes:
        return stream.read(files.CHUNK + 1)


class CoverInput(serializers.Serializer):
    file = serializers.FileField()


class MaterialViewSet(SummaryMixin, TenantViewSet):
    required = {
        "summary": "course.view",
        "list": "course.view",
        "create": "material.upload",
        "chunk": "material.upload",
        "partial_update": "material.upload",
        "destroy": "material.upload",
        "replace": "material.upload",
        "cover": "material.upload",
    }
    search = ["title", "file_name", "topic__title"]
    filters = {
        "id": "public_id",
        "course": "course__public_id",
        "topic": "topic__public_id",
        "subject": "topic__lesson__subject__public_id",
        "kind": "kind",
        "uploaded_by": "uploaded_by__memberships__public_id",
        "status": "status",
    }
    sortable = {"added": "created_at", "title": "title", "pages": "page_count", "size": "size"}
    by_subject = [
        "course__title",
        "course_id",
        # What belongs to the whole course comes first.
        F("topic__lesson__subject__order").asc(nulls_first=True),
        "topic__lesson__subject_id",
    ]

    def states(self):
        return {str(s): Q(status=s) for s in Material.Status}

    def get_queryset(self):
        mine = selectors.courses_for(self.request.membership)
        if self.action in ("chunk", "destroy"):  # these also reach unfinished uploads
            return Material.objects.filter(course__in=mine).select_related("academy")
        found = selectors.materials(course__in=mine).select_related("topic__lesson__subject")
        if self.request.query_params.get("view") == "pdf":
            found = found.filter(file_name__iendswith=".pdf")
        return found

    def get_throttles(self):
        # One large video is hundreds of pieces; the size limits already cap them.
        return [] if self.action == "chunk" else super().get_throttles()

    def _out(self, items, **kwargs):
        context = {"membership": self.request.membership}
        return LibraryMaterialSerializer(items, context=context, **kwargs)

    def list(self, request):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        return self.get_paginated_response(self._out(page, many=True).data)

    def create(self, request):
        data = self.valid(MaterialInput)
        course = data.pop("course")
        if not selectors.courses_for(request.membership).filter(pk=course.pk).exists():
            raise exceptions.NotFound
        m = services.add_material(course, actor=request.user, **data)
        body = {**self._out(m).data, "ready": m.ready, "chunk_size": files.CHUNK}
        return Response(body, status=201)

    @action(detail=True, methods=["put"], parser_classes=[PieceParser])
    def chunk(self, request, public_id):
        m = self.get_object()
        if m.uploaded_by_id != request.user.pk:
            raise exceptions.PermissionDenied("Someone else is uploading this file.")
        offset = request.query_params.get("offset", "")
        if not offset.isdecimal():
            raise exceptions.ValidationError({"offset": ["Give a number."]})
        m = services.add_chunk(m, int(offset), request.data, actor=request.user)
        return Response({"received": m.received, "ready": m.ready})

    def _check_owner(self, material) -> None:
        mine = material.uploaded_by_id == self.request.user.pk
        if not mine and not can(self.request, "material.delete"):
            raise exceptions.PermissionDenied("You can change only what you uploaded yourself.")

    def partial_update(self, request, public_id):
        m = self.get_object()
        self._check_owner(m)
        data = self.valid(MaterialEdit, instance=m, partial=True)
        before = audit.snapshot(m, list(data))
        with transaction.atomic():
            m = services.update_material(m, **data)
            who = {"actor": request.user, "academy": request.academy}
            audit.record_update("material.updated", m, before, **who)
        return Response(self._out(m).data)

    @action(detail=True, methods=["post"])
    def replace(self, request, public_id):
        """Then send the new file to the `chunk` address of the id this gives."""
        m = self.get_object()
        self._check_owner(m)
        new = services.replace_file(m, actor=request.user, **self.valid(ReplaceInput))
        body = {"id": new.public_id, "ready": new.ready, "chunk_size": files.CHUNK}
        return Response(body, status=201)

    @action(detail=True, methods=["put", "delete"], parser_classes=[MultiPartParser])
    def cover(self, request, public_id):
        m = self.get_object()
        self._check_owner(m)
        if request.method == "DELETE":
            services.remove_cover(m)
        else:
            services.set_cover(m, self.valid(CoverInput)["file"])
        return Response(self._out(self.get_object()).data)

    def destroy(self, request, public_id):
        m = self.get_object()
        self._check_owner(m)
        services.delete_material(m, actor=request.user)
        return Response(status=204)


SENDABLE = {
    model._meta.label_lower: model
    for model in (
        Material,
        MaterialCover,
        CourseImage,
        SubmissionFile,
        AnswerFile,
        CertificateImage,
        EmployeeDocument,
        ExpenseReceipt,
        Resume,
        NoticeFile,
        VoucherFile,
        BillFile,
    )
}


@require_safe
def file(request, token):
    """Send a lesson file, or one a student handed in. The signed link stands in for signing in,
    because a video player cannot send an access token."""
    try:
        kind, file_id, member_id = files.read_link(token)
    except signing.BadSignature:
        raise Http404 from None
    found = SENDABLE[kind].objects.all_tenants().select_related("academy")
    found = found.filter(public_id=file_id).exclude(academy__status="cancelled")
    if kind == Material._meta.label_lower:
        found = found.filter(ready=True)
    m = found.first()
    if m is None:
        raise Http404
    # Suspending someone closes their links too.
    member = (
        Membership.objects.all_tenants()
        .select_related("role")
        .filter(public_id=member_id, status="active", user__is_active=True)
        .filter(academy_id=m.academy_id)
        .first()
    )
    if member is None:
        raise Http404
    if isinstance(m, Material | MaterialCover):
        with tenant_context(m.academy_id):
            if not may_open(member, m if isinstance(m, Material) else m.material):
                raise Http404
    if isinstance(m, CourseImage):
        with tenant_context(m.academy_id):
            if not may_see_course(member, m.course):
                raise Http404
    if isinstance(m, EmployeeDocument | ExpenseReceipt):
        owner = m if isinstance(m, EmployeeDocument) else m.claim
        needed = "employee.view_private" if owner is m else "expense.view"
        with tenant_context(m.academy_id):
            is_own = owner.employee.membership_id == member.pk
            if not is_own and needed not in role_permissions(member.role):
                # Someone who has to decide about a claim needs its receipts.
                if owner is m or not inbox.may_see_claim(member, owner):
                    raise Http404
    if isinstance(m, VoucherFile | BillFile):
        owner = m.voucher if isinstance(m, VoucherFile) else m.bill
        enough = {"books.view"}
        if isinstance(m, BillFile):
            enough.add("bill.manage" if owner.kind == "bill" else "invoice.manage")
        with tenant_context(m.academy_id):
            is_own = owner.by_user_id == member.user_id
            if not is_own and enough.isdisjoint(role_permissions(member.role)):
                if not inbox.may_see_paid(member, owner.public_id):
                    raise Http404
    if isinstance(m, Resume | NoticeFile):
        with tenant_context(m.academy_id):
            may_see = talent.may_see_resume if isinstance(m, Resume) else talent.may_see_notice
            if not may_see(member, m):
                raise Http404
    if not files.path_of(m).exists():
        raise Http404
    return files.respond(m, request)
