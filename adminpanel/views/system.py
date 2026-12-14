import logging

from django.conf import settings
from django.contrib import messages
from django.core.cache import cache
from django.db import DatabaseError, connection
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.generic import FormView, TemplateView

from adminpanel import forms
from adminpanel.mixins import PanelListView, SuperAdminMixin
from common.exceptions import BusinessError
from common.models import AuditLog
from notifications.models import Announcement
from notifications.services import broadcast


class AuditListView(PanelListView):
    section = "audit"
    title = "Audit log"
    table_template = "adminpanel/tables/audit.html"
    filter_class = forms.AuditFilter
    csv_columns = [
        ("When", lambda a: a.created_at),
        ("Actor", lambda a: a.actor.email if a.actor else "System"),
        ("Action", lambda a: a.action),
        ("Object", lambda a: a.object_label),
        ("Academy", lambda a: a.academy.name if a.academy else ""),
        ("Before", lambda a: a.before or ""),
        ("After", lambda a: a.after or ""),
        ("Reason", lambda a: a.reason),
        ("IP", lambda a: a.ip),
    ]

    def base_queryset(self):
        return AuditLog.objects.select_related("actor", "academy")

    def apply_filters(self, qs, data):
        if q := data.get("q"):
            qs = qs.filter(
                Q(object_label__icontains=q)
                | Q(actor__email__icontains=q)
                | Q(academy__name__icontains=q)
            )
        if action := data.get("action"):
            qs = qs.filter(action__startswith=action)
        if start := data.get("date_from"):
            qs = qs.filter(created_at__date__gte=start)
        if end := data.get("date_to"):
            qs = qs.filter(created_at__date__lte=end)
        return qs


class AnnouncementListView(PanelListView):
    section = "announcements"
    title = "Announcements"
    table_template = "adminpanel/tables/announcements.html"
    filter_class = forms.SearchForm

    def base_queryset(self):
        return Announcement.objects.select_related("sent_by")

    def apply_filters(self, qs, data):
        if q := data.get("q"):
            qs = qs.filter(subject__icontains=q)
        return qs

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            primary_url=reverse("adminpanel:announcement_new"),
            primary_label="New announcement",
            **kwargs,
        )


class AnnouncementCreateView(SuperAdminMixin, FormView):
    section = "announcements"
    template_name = "adminpanel/form.html"
    form_class = forms.BroadcastForm

    def form_valid(self, form):
        try:
            item = broadcast(actor=self.request.user, **form.cleaned_data)
        except BusinessError as exc:
            form.add_error(None, str(exc))
            return self.form_invalid(form)
        messages.success(self.request, f"Sending to {item.recipient_count} academy admin(s).")
        return redirect("adminpanel:announcements")

    def get_context_data(self, **kwargs):
        url = reverse("adminpanel:announcements")
        return super().get_context_data(
            title="New announcement",
            parent_label="Announcements",
            parent_url=url,
            back_url=url,
            submit_label="Send announcement",
            **kwargs,
        )


def _database_ok() -> bool:
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        return True
    except DatabaseError:
        return False


def _cache_ok() -> bool:
    try:
        cache.set("health", "ok", 10)
        return cache.get("health") == "ok"
    except Exception:  # any driver error means "down"; report it rather than crash the page
        logging.getLogger(__name__).exception("cache health check failed")
        return False


class SystemView(SuperAdminMixin, TemplateView):
    section = "system"
    template_name = "adminpanel/system.html"

    def get_context_data(self, **kwargs):
        redis = bool(settings.CELERY_BROKER_URL)
        smtp = settings.EMAIL_BACKEND.endswith("smtp.EmailBackend")
        checks = [
            ("Database", _database_ok(), "PostgreSQL connection"),
            (
                "Cache",
                _cache_ok(),
                "Redis" if settings.REDIS_URL_CACHE else "Local memory (development)",
            ),
            (
                "Background jobs",
                redis or None,
                "Celery with Redis" if redis else "No Redis: jobs run inside requests",
            ),
            (
                "Email",
                smtp or None,
                f"SMTP via {settings.EMAIL_HOST}" if smtp else "Printed to the terminal",
            ),
        ]
        config = [
            ("Version", settings.APP_VERSION),
            ("Trial length", f"{settings.TRIAL_DAYS} days"),
            ("Payment grace period", f"{settings.BILLING_GRACE_DAYS} days"),
            ("Platform currency", settings.PLATFORM_CURRENCY),
            ("Platform domain", settings.PLATFORM_DOMAIN),
            ("Display timezone", settings.TIME_ZONE),
        ]
        return super().get_context_data(checks=checks, config=config, **kwargs)


def health(request):
    ok = _database_ok()
    return JsonResponse({"status": "ok" if ok else "down"}, status=200 if ok else 503)


def _error(request, status: int, title: str, message: str):
    context = {"title": title, "message": message}
    return render(request, "account/message.html", context, status=status)


def error_403(request, exception=None):
    return _error(request, 403, "No access", "This page is for B Academia Super Admins.")


def error_404(request, exception=None):
    return _error(request, 404, "Page not found", "The link may be old, or the item was removed.")


def error_500(request):
    return _error(request, 500, "Something went wrong", "Please try again in a moment.")
