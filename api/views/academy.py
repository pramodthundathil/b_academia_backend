from django.db import transaction
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from api.permissions import ANY_MEMBER, can
from api.serializers import (
    AcademySerializer,
    BrandingSerializer,
    EnrollmentSerializer,
    InvoiceSerializer,
    PaymentProofInput,
)
from api.views.base import TenantViewSet
from common import audit
from common.gst import STATE_NAMES
from courses.selectors import courses_for
from enrollments import selectors as enrollments
from rbac.models import Membership
from tenants import billing, payments, selectors, services
from tenants.models import BillingSettings, PlatformInvoice


class AcademyView(APIView):
    required = {"get": "academy.view", "patch": "academy.update"}

    def get(self, request):
        states = [{"value": k, "label": v} for k, v in STATE_NAMES.items()]
        return Response({**AcademySerializer(request.academy).data, "states": states})

    def patch(self, request):
        s = AcademySerializer(request.academy, data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        for key, value in s.validated_data.items():
            setattr(request.academy, key, value)
        services.update_academy(request.academy, actor=request.user)
        return Response(AcademySerializer(request.academy).data)


class BrandingView(APIView):
    required = {"get": ANY_MEMBER, "patch": "academy.branding_manage"}

    def get(self, request):
        return Response(BrandingSerializer(request.academy.branding).data)

    @transaction.atomic
    def patch(self, request):
        branding = request.academy.branding
        fields = BrandingSerializer.Meta.fields
        before = audit.snapshot(branding, fields)
        s = BrandingSerializer(branding, data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        s.save()
        audit.record(
            "academy.branding_updated",
            request.academy,
            actor=request.user,
            academy=request.academy,
            before=before,
            after=audit.snapshot(branding, fields),
        )
        return Response(s.data)


class SubscriptionView(APIView):
    """The academy's own plan with us: usage, limits and the next bill."""

    required = {"get": "academy.billing_view"}

    def get(self, request):
        academy = selectors.academies_with_plan().get(pk=request.academy.pk)
        sub, config = academy.subscription, BillingSettings.load()
        bill = billing.quote(academy, sub, config)
        return Response(
            {
                "plan": sub.plan.name,
                "period": sub.plan_price.label,
                "status": sub.status,
                "trial_ends_at": sub.trial_ends_at,
                "trial_days_left": sub.trial_days_left,
                "paid_ahead": sub.is_paid_ahead,
                "paid_until": sub.current_period_end,
                "discount": sub.active_discount.name if sub.active_discount else "",
                "next_bill": bill.gst.total,
                "next_bill_gst": bill.gst.tax,
                "usage": selectors.usage_vs_limits(academy, sub.plan),
            }
        )


class InvoiceViewSet(TenantViewSet):
    required = {
        "list": "academy.billing_view",
        "pay": "academy.billing_manage",
        "confirm": "academy.billing_manage",
    }
    allowed_when_suspended = True  # paying is how an academy comes back
    filters = {"status": "status"}

    def get_queryset(self):
        # Platform invoices are not tenant-scoped by the manager, so scope them here.
        return PlatformInvoice.objects.filter(academy=self.request.academy).select_related("plan")

    def list(self, request):
        return self.paginated(self.filter_queryset(self.get_queryset()), InvoiceSerializer)

    @action(detail=True, methods=["post"])
    def pay(self, request, public_id):
        return Response(payments.start(self.get_object(), actor=request.user))

    @action(detail=True, methods=["post"])
    def confirm(self, request, public_id):
        invoice, proof = self.get_object(), self.valid(PaymentProofInput)
        payments.confirm(invoice, actor=request.user, **proof)
        return Response({"paid": True})


class DashboardView(APIView):
    """Counts and short lists, limited to what this person may see."""

    required = {"get": ANY_MEMBER}

    def get(self, request):
        me, data = request.membership, {"counts": []}

        def count(label, link, queryset):
            data["counts"].append({"label": label, "link": link, "value": queryset.count()})

        active = Membership.objects.filter(status=Membership.Status.ACTIVE)
        seen = enrollments.enrollments_for(me)
        if can(request, "report.view"):
            if can(request, "student.view"):
                count("Active students", "/students", active.filter(role__base_type="student"))
            if can(request, "trainer.view"):
                count("Trainers", "/trainers", active.filter(role__base_type="trainer"))
        if can(request, "course.view"):
            count("Published courses", "/courses", courses_for(me).filter(status="published"))
        if can(request, "enrollment.view"):
            count("Active enrolments", "/enrollments", seen.filter(status="active"))
            data["recent"] = EnrollmentSerializer(seen[:5], many=True).data
            data["expiring"] = EnrollmentSerializer(enrollments.expiring(me)[:5], many=True).data
        if can(request, "payment.view"):
            data["revenue_30_days"] = enrollments.revenue(30)
        return Response(data)
