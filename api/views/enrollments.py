from rest_framework.decorators import action
from rest_framework.response import Response

from api.permissions import can
from api.serializers import (
    EnrollInput,
    EnrollmentLogSerializer,
    EnrollmentRow,
    EnrollmentSerializer,
    ExtendInput,
    GrantAccessInput,
    PaymentSerializer,
    ReasonInput,
    RecordPaymentInput,
    RenewInput,
)
from api.views.base import TenantViewSet
from courses.selectors import is_trainer, with_trainers
from enrollments import selectors, services
from enrollments.models import Payment

PAYMENT_LINKS = (
    "enrollment__student__user",
    "enrollment__course",
    "subject_access__subject",
    "recorded_by",
)


class EnrollmentViewSet(TenantViewSet):
    required = {
        "list": "enrollment.view",
        "retrieve": "enrollment.view",
        "create": "enrollment.create",
        "record_payment": "enrollment.create",
        "grant_access": "enrollment.create",
        "renew": "enrollment.create",
        "extend": "enrollment.extend",
        "freeze": "enrollment.extend",
        "unfreeze": "enrollment.extend",
        "revoke": "enrollment.revoke",
    }
    search = ["student__user__full_name", "student__user__email", "course__title"]
    filters = {
        "status": "status",
        "student": "student__public_id",
        "course": "course__public_id",
    }
    sortable = {"added": "created_at", "expires": "access_expires_at"}

    def states(self):
        return selectors.enrollment_states()

    def get_queryset(self):
        return selectors.enrollments_for(self.request.membership)

    def list(self, request):
        rows = self.get_queryset().prefetch_related(with_trainers("course__"))
        return self.paginated(self.filter_queryset(rows), EnrollmentRow)

    def retrieve(self, request, public_id):
        e = self.get_object()
        logs = e.logs.model.objects.filter(enrollment=e).select_related("by_user")[:50]
        data = {
            **EnrollmentSerializer(e).data,
            "logs": EnrollmentLogSerializer(logs, many=True).data,
        }
        if can(request, "payment.view"):
            payments = Payment.objects.filter(enrollment=e).select_related(*PAYMENT_LINKS)[:50]
            data["payments"] = PaymentSerializer(payments, many=True).data
        return Response(data)

    def create(self, request):
        data = self.valid(EnrollInput)
        e = services.enroll(request.academy, actor=request.user, **data)
        return Response(EnrollmentSerializer(e).data, status=201)

    def _act(self, service, serializer) -> Response:
        data = self.valid(serializer)
        e = service(self.get_object(), actor=self.request.user, **data)
        return Response(EnrollmentSerializer(e).data)

    @action(detail=True, methods=["post"])
    def extend(self, request, public_id):
        return self._act(services.extend, ExtendInput)

    @action(detail=True, methods=["post"])
    def freeze(self, request, public_id):
        return self._act(services.freeze, ReasonInput)

    @action(detail=True, methods=["post"])
    def unfreeze(self, request, public_id):
        return self._act(services.unfreeze, ReasonInput)

    @action(detail=True, methods=["post"])
    def revoke(self, request, public_id):
        return self._act(services.revoke, ReasonInput)

    @action(detail=True, methods=["post"], url_path="record-payment")
    def record_payment(self, request, public_id):
        return self._act(services.record_manual_payment, RecordPaymentInput)

    @action(detail=True, methods=["post"], url_path="grant-access")
    def grant_access(self, request, public_id):
        return self._act(services.grant_without_payment, GrantAccessInput)

    @action(detail=True, methods=["post"])
    def renew(self, request, public_id):
        return self._act(services.renew, RenewInput)


class PaymentViewSet(TenantViewSet):
    required = {"list": "payment.view"}
    search = ["enrollment__student__user__full_name", "enrollment__course__title", "reference"]
    filters = {"method": "method", "student": "enrollment__student__public_id"}
    sortable = {"paid": "paid_at", "amount": "amount"}

    def get_queryset(self):
        payments = Payment.objects.select_related(*PAYMENT_LINKS)
        if is_trainer(self.request.membership):
            payments = payments.filter(
                enrollment__course__coursetrainer__trainer=self.request.membership
            )
        return payments

    def list(self, request):
        return self.paginated(self.filter_queryset(self.get_queryset()), PaymentSerializer)
