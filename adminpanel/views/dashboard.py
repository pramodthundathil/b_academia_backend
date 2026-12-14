from django.conf import settings
from django.views.generic import TemplateView

from adminpanel.mixins import SuperAdminMixin
from common.models import AuditLog
from tenants import selectors

RANGES = {"7": "7 days", "30": "30 days", "90": "90 days", "365": "12 months"}


class DashboardView(SuperAdminMixin, TemplateView):
    template_name = "adminpanel/dashboard.html"
    section = "dashboard"

    def get_context_data(self, **kwargs):
        days = self.request.GET.get("days")
        days = days if days in RANGES else "30"
        return super().get_context_data(
            stats=selectors.dashboard_stats(int(days)),
            trials=selectors.trials_ending(),
            overdue=selectors.overdue_invoices(),
            activity=AuditLog.objects.select_related("actor")[:8],
            ranges=RANGES,
            days=days,
            currency=settings.PLATFORM_CURRENCY,
            **kwargs,
        )
