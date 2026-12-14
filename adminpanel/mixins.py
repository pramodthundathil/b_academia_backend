import csv
from datetime import datetime

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse, StreamingHttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.views.generic import FormView, ListView

from common.dates import financial_year
from common.exceptions import BusinessError


class SuperAdminMixin(LoginRequiredMixin):
    """Signed-in platform admins only. Anonymous -> login, anyone else -> 403."""

    section = ""

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not request.user.is_platform_admin:
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        return super().get_context_data(section=self.section, **kwargs)


class _Echo:
    def write(self, value):
        return value


def _safe_cell(value) -> str:
    """Stop spreadsheets from running user text as a formula."""
    if isinstance(value, datetime):
        value = timezone.localtime(value).strftime("%Y-%m-%d %H:%M")
    text = "" if value is None else str(value)
    return f"'{text}" if text[:1] in "=+-@\t\r" and text else text


class PanelListView(SuperAdminMixin, ListView):
    """A paginated, searchable, sortable list. HTMX requests receive only the table."""

    paginate_by = settings.PANEL_PAGE_SIZE
    title = ""
    table_template = ""
    template_name = "adminpanel/list.html"
    filter_class = None
    sortable: dict[str, str] = {}  # ?sort= key -> model field
    csv_columns: list[tuple] = []  # (heading, function)

    def get_template_names(self):
        if self.request.headers.get("HX-Request"):
            return ["adminpanel/_results.html"]
        return [self.template_name]

    def base_queryset(self):
        raise NotImplementedError

    def apply_filters(self, qs, data):
        return qs

    def get_queryset(self):
        self.filter_form = self.filter_class(self.request.GET)
        self.filter_form.is_valid()  # unusable values are simply ignored
        qs = self.apply_filters(self.base_queryset(), self.filter_form.cleaned_data)
        self.sort = self.request.GET.get("sort", "")
        field = self.sortable.get(self.sort.lstrip("-"))
        if field:
            qs = qs.order_by(f"-{field}" if self.sort.startswith("-") else field, "-id")
        return qs

    def paginate_queryset(self, queryset, page_size):
        """Out-of-range pages show the last page instead of an error."""
        paginator = self.get_paginator(queryset, page_size)
        page = paginator.get_page(self.request.GET.get("page"))
        return paginator, page, page.object_list, page.has_other_pages()

    def get(self, request, *args, **kwargs):
        if request.GET.get("export") == "csv" and self.csv_columns:
            return self.export_csv()
        return super().get(request, *args, **kwargs)

    def export_csv(self):
        writer = csv.writer(_Echo())
        rows = self.get_queryset()

        def stream():
            yield writer.writerow([heading for heading, _ in self.csv_columns])
            for row in rows.iterator(chunk_size=500):
                yield writer.writerow([_safe_cell(fn(row)) for _, fn in self.csv_columns])

        response = StreamingHttpResponse(stream(), content_type="text/csv; charset=utf-8")
        name = self.title.lower().replace(" ", "-")
        response["Content-Disposition"] = f'attachment; filename="{name}.csv"'
        return response

    def get_context_data(self, **kwargs):
        params = self.request.GET.copy()
        for key in ("page", "export"):
            params.pop(key, None)
        page_query = params.urlencode()
        params.pop("sort", None)
        ctx = super().get_context_data(
            title=self.title,
            table_template=self.table_template,
            filter_form=self.filter_form,
            page_query=page_query,
            sort_query=params.urlencode(),
            sort=self.sort,
            can_export=bool(self.csv_columns),
            is_filtered=any(v for k, v in params.items()),
            **kwargs,
        )
        ctx["page_range"] = ctx["paginator"].get_elided_page_range(
            ctx["page_obj"].number, on_each_side=1, on_ends=1
        )
        return ctx


class ActionView(SuperAdminMixin, FormView):
    """One confirmed action: GET shows the dialog, POST performs it.

    Works as an HTMX dialog, and as a normal page when JavaScript is unavailable.
    """

    title = message = button = success = ""
    danger = False

    def get_template_names(self):
        if self.request.headers.get("HX-Request"):
            return ["adminpanel/_action.html"]
        return ["adminpanel/action.html"]

    def perform(self, data):
        raise NotImplementedError

    def get_back_url(self):
        raise NotImplementedError

    def form_valid(self, form):
        try:
            self.perform(form.cleaned_data)
        except BusinessError as exc:
            form.add_error(None, str(exc))
            return self.form_invalid(form)
        messages.success(self.request, self.success)
        if self.request.headers.get("HX-Request"):
            return HttpResponse(headers={"HX-Redirect": self.get_back_url()})
        return redirect(self.get_back_url())

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            title=self.title,
            message=self.message,
            button=self.button or self.title,
            danger=self.danger,
            back_url=self.get_back_url(),
            **kwargs,
        )


class PanelFormMixin(SuperAdminMixin):
    """Add and edit pages. `save` calls the service that owns the record."""

    template_name = "adminpanel/form.html"
    slug_field = slug_url_kwarg = "public_id"
    title = parent_label = parent_url_name = success = ""

    def save(self, obj):
        raise NotImplementedError

    def form_valid(self, form):
        try:
            self.save(form.instance)
        except BusinessError as exc:
            form.add_error(None, str(exc))
            return self.form_invalid(form)
        messages.success(self.request, self.success)
        return redirect(self.parent_url_name)

    def get_context_data(self, **kwargs):
        url = reverse(self.parent_url_name)
        return super().get_context_data(
            title=self.title,
            parent_label=self.parent_label,
            parent_url=url,
            back_url=url,
            **kwargs,
        )


def date_range(form) -> tuple:
    """The chosen dates. Defaults to the current financial year."""
    start, end = financial_year(timezone.localdate())
    data = getattr(form, "cleaned_data", {})
    start, end = data.get("date_from") or start, data.get("date_to") or end
    return (start, end) if start <= end else (end, start)
