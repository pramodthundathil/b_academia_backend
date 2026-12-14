from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils.functional import cached_property
from django.views.generic import CreateView, TemplateView, UpdateView

from accounting import selectors, services
from accounting.models import Account, Category, Entry
from adminpanel import forms
from adminpanel.mixins import (
    ActionView,
    PanelFormMixin,
    PanelListView,
    SuperAdminMixin,
    date_range,
)
from common.dates import day_bounds


class OverviewView(SuperAdminMixin, TemplateView):
    section = "accounting"
    template_name = "adminpanel/accounting.html"

    def get_context_data(self, **kwargs):
        form = forms.DateRangeForm(self.request.GET)
        form.is_valid()
        start, end = date_range(form)
        return super().get_context_data(
            form=forms.DateRangeForm(initial={"date_from": start, "date_to": end}),
            start=start,
            end=end,
            **selectors.overview(start, end),
            **kwargs,
        )


class EntryListView(PanelListView):
    section = "entries"
    title = "Income and expenses"
    table_template = "adminpanel/tables/entries.html"
    filter_class = forms.EntryFilter
    sortable = {"date": "date", "amount": "amount"}
    csv_columns = [
        ("Date", lambda e: e.date),
        ("Type", lambda e: e.get_kind_display()),
        ("Category", lambda e: e.category.name),
        ("Paid to or from", lambda e: e.party),
        ("Account", lambda e: e.account.name),
        ("Total", lambda e: e.amount),
        ("GST inside total", lambda e: e.tax),
        ("Reference", lambda e: e.reference),
        ("Note", lambda e: e.note),
        ("Void", lambda e: "Yes" if e.is_void else ""),
    ]

    def base_queryset(self):
        return Entry.objects.select_related("category", "account", "invoice")

    def apply_filters(self, qs, data):
        if q := data.get("q"):
            qs = qs.filter(Q(party__icontains=q) | Q(reference__icontains=q) | Q(note__icontains=q))
        for field in ("kind", "category", "account"):
            if value := data.get(field):
                qs = qs.filter(**{field: value})
        if start := data.get("date_from"):
            qs = qs.filter(date__gte=start)
        if end := data.get("date_to"):
            qs = qs.filter(date__lte=end)
        return qs

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            primary_url=reverse("adminpanel:entry_new"), primary_label="Add entry", **kwargs
        )


class EntryFormMixin(PanelFormMixin):
    section = "entries"
    form_class = forms.EntryForm
    model = Entry
    parent_label = "Income and expenses"
    parent_url_name = "adminpanel:entries"
    success = "Entry saved."

    def save(self, obj):
        services.save_entry(obj, actor=self.request.user)


class EntryCreateView(EntryFormMixin, CreateView):
    title = "Add entry"


class EntryEditView(EntryFormMixin, UpdateView):
    title = "Edit entry"

    def get_object(self, queryset=None):
        entry = super().get_object(queryset)
        if entry.invoice_id or entry.is_void:
            raise Http404
        return entry

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            danger_url=reverse("adminpanel:entry_void", args=[self.kwargs["public_id"]]),
            danger_label="Void entry",
            **kwargs,
        )


class VoidEntryView(ActionView):
    section = "entries"
    title = "Void entry"
    message = "The entry stays in the list but no longer counts."
    form_class = forms.SensitiveForm
    danger = True
    success = "Entry voided."

    @cached_property
    def entry(self):
        return get_object_or_404(Entry, public_id=self.kwargs["public_id"])

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "user": self.request.user}

    def get_back_url(self):
        return reverse("adminpanel:entries")

    def perform(self, data):
        services.void_entry(self.entry, actor=self.request.user, reason=data["reason"])


class GstReportView(PanelListView):
    section = "gst"
    title = "GST report"
    table_template = "adminpanel/tables/gst.html"
    filter_class = forms.GstFilter
    sortable = {"issued": "issued_at"}
    csv_columns = [
        ("Invoice", lambda i: i.number),
        ("Date", lambda i: i.issued_at),
        ("Customer", lambda i: i.buyer.get("name", i.academy.name)),
        ("GSTIN", lambda i: i.buyer.get("gstin", "")),
        ("Place of supply", lambda i: i.place_of_supply),
        ("SAC", lambda i: i.seller.get("sac_code", "")),
        ("Taxable value", lambda i: i.amount),
        ("Rate %", lambda i: i.gst_rate),
        ("CGST", lambda i: i.cgst),
        ("SGST", lambda i: i.sgst),
        ("IGST", lambda i: i.igst),
        ("Invoice total", lambda i: i.total),
        ("Status", lambda i: i.get_status_display()),
    ]

    def base_queryset(self):
        return selectors.gst_invoices().select_related("academy")

    def apply_filters(self, qs, data):
        if q := data.get("q"):
            qs = qs.filter(
                Q(number__icontains=q)
                | Q(academy__name__icontains=q)
                | Q(buyer__gstin__icontains=q)
            )
        self.start, self.end = date_range(self.filter_form)
        since, until = day_bounds(self.start, self.end)
        return qs.filter(issued_at__gte=since, issued_at__lt=until)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx.update(
            totals=selectors.gst_totals(ctx["paginator"].object_list),
            start=self.start,
            end=self.end,
        )
        return ctx


class AccountListView(PanelListView):
    section = "entries"
    title = "Accounts"
    table_template = "adminpanel/tables/accounts.html"
    filter_class = forms.SearchForm

    def base_queryset(self):
        return selectors.accounts_with_balance().order_by("name")

    def apply_filters(self, qs, data):
        return qs.filter(name__icontains=data["q"]) if data.get("q") else qs

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            primary_url=reverse("adminpanel:account_new"), primary_label="Add account", **kwargs
        )


class AccountFormMixin(PanelFormMixin):
    section = "entries"
    form_class = forms.AccountForm
    model = Account
    parent_label = "Accounts"
    parent_url_name = "adminpanel:accounts"
    success = "Account saved."

    def save(self, obj):
        services.save_account(obj, actor=self.request.user)


class AccountCreateView(AccountFormMixin, CreateView):
    title = "Add account"


class AccountEditView(AccountFormMixin, UpdateView):
    title = "Edit account"


class CategoryListView(PanelListView):
    section = "entries"
    title = "Categories"
    table_template = "adminpanel/tables/categories.html"
    filter_class = forms.SearchForm

    def base_queryset(self):
        return Category.objects.all()

    def apply_filters(self, qs, data):
        return qs.filter(name__icontains=data["q"]) if data.get("q") else qs

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            primary_url=reverse("adminpanel:category_new"), primary_label="Add category", **kwargs
        )


class CategoryFormMixin(PanelFormMixin):
    section = "entries"
    form_class = forms.CategoryForm
    model = Category
    parent_label = "Categories"
    parent_url_name = "adminpanel:categories"
    success = "Category saved."

    def save(self, obj):
        services.save_category(obj, actor=self.request.user)


class CategoryCreateView(CategoryFormMixin, CreateView):
    title = "Add category"


class CategoryEditView(CategoryFormMixin, UpdateView):
    title = "Edit category"
