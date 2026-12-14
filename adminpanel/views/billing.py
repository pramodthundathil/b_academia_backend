from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property
from django.views.generic import CreateView, DetailView, UpdateView

from adminpanel import forms
from adminpanel.mixins import ActionView, PanelFormMixin, PanelListView, SuperAdminMixin
from tenants import services
from tenants.models import (
    AcademySubscription,
    BillingSettings,
    Discount,
    PlatformInvoice,
    PlatformPlan,
)


class PlanListView(PanelListView):
    section = "plans"
    title = "Plans"
    table_template = "adminpanel/tables/plans.html"
    filter_class = forms.SearchForm

    def base_queryset(self):
        return PlatformPlan.objects.annotate(academies=Count("subscriptions")).prefetch_related(
            "prices"
        )

    def apply_filters(self, qs, data):
        if q := data.get("q"):
            qs = qs.filter(Q(name__icontains=q) | Q(code__icontains=q))
        return qs

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            primary_url=reverse("adminpanel:plan_new"), primary_label="Add plan", **kwargs
        )


class PlanFormMixin(PanelFormMixin):
    section = "plans"
    template_name = "adminpanel/plan_form.html"
    form_class = forms.PlanForm
    model = PlatformPlan
    parent_label = "Plans"
    parent_url_name = "adminpanel:plans"
    success = "Plan saved."

    def get_object(self, queryset=None):
        return super().get_object(queryset) if "public_id" in self.kwargs else None

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        form = self.get_form()
        self.prices = forms.PlanPriceFormSet(request.POST, instance=form.instance)
        if form.is_valid() & self.prices.is_valid():
            return self.form_valid(form)
        return self.form_invalid(form)

    def save(self, obj):
        changed = [f.instance for f in self.prices if f.has_changed()]
        services.save_plan(obj, changed, actor=self.request.user)

    def get_context_data(self, **kwargs):
        prices = getattr(self, "prices", None) or forms.PlanPriceFormSet(instance=self.object)
        return super().get_context_data(prices=prices, **kwargs)


class PlanCreateView(PlanFormMixin, CreateView):
    title = "Add plan"


class PlanEditView(PlanFormMixin, UpdateView):
    title = "Edit plan"


class DiscountListView(PanelListView):
    section = "discounts"
    title = "Discounts"
    table_template = "adminpanel/tables/discounts.html"
    filter_class = forms.SearchForm

    def base_queryset(self):
        return Discount.objects.annotate(academies=Count("subscriptions")).order_by("name")

    def apply_filters(self, qs, data):
        if q := data.get("q"):
            qs = qs.filter(name__icontains=q)
        return qs

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            primary_url=reverse("adminpanel:discount_new"), primary_label="Add discount", **kwargs
        )


class DiscountFormMixin(PanelFormMixin):
    section = "discounts"
    form_class = forms.DiscountForm
    model = Discount
    parent_label = "Discounts"
    parent_url_name = "adminpanel:discounts"
    success = "Discount saved."

    def save(self, obj):
        services.save_discount(obj, actor=self.request.user)


class DiscountCreateView(DiscountFormMixin, CreateView):
    title = "Add discount"


class DiscountEditView(DiscountFormMixin, UpdateView):
    title = "Edit discount"


class BillingSettingsView(PanelFormMixin, UpdateView):
    section = "billing_settings"
    title = "Billing settings"
    form_class = forms.BillingSettingsForm
    parent_label = "Invoices"
    parent_url_name = "adminpanel:invoices"
    success = "Billing settings saved. They apply to new invoices."

    def get_object(self, queryset=None):
        return BillingSettings.load()

    def save(self, obj):
        services.save_billing_settings(obj, actor=self.request.user)


class SubscriptionListView(PanelListView):
    section = "subscriptions"
    title = "Subscriptions"
    table_template = "adminpanel/tables/subscriptions.html"
    filter_class = forms.SubscriptionFilter
    sortable = {
        "academy": "academy__name",
        "status": "status",
        "trial": "trial_ends_at",
        "paid": "current_period_end",
    }
    csv_columns = [
        ("Academy", lambda s: s.academy.name),
        ("Plan", lambda s: s.plan.name),
        ("Billing", lambda s: s.plan_price.label),
        ("Status", lambda s: s.get_status_display()),
        ("Trial ends", lambda s: s.trial_ends_at),
        ("Paid until", lambda s: s.current_period_end),
    ]

    def base_queryset(self):
        return AcademySubscription.objects.select_related("academy", "plan", "plan_price")

    def apply_filters(self, qs, data):
        if q := data.get("q"):
            qs = qs.filter(academy__name__icontains=q)
        if status := data.get("status"):
            qs = qs.filter(status=status)
        if plan := data.get("plan"):
            qs = qs.filter(plan=plan)
        return qs


class InvoiceListView(PanelListView):
    section = "invoices"
    title = "Invoices"
    table_template = "adminpanel/tables/invoices.html"
    filter_class = forms.InvoiceFilter
    sortable = {"issued": "issued_at", "due": "due_at", "amount": "amount", "status": "status"}
    csv_columns = [
        ("Invoice", lambda i: i.number),
        ("Academy", lambda i: i.academy.name),
        ("Plan", lambda i: i.plan.name),
        ("Taxable value", lambda i: i.amount),
        ("GST", lambda i: i.tax),
        ("Total", lambda i: i.total),
        ("Currency", lambda i: i.currency),
        ("Status", lambda i: i.get_status_display()),
        ("Issued", lambda i: i.issued_at),
        ("Paid", lambda i: i.paid_at),
        ("Reference", lambda i: i.payment_reference),
    ]

    def base_queryset(self):
        return PlatformInvoice.objects.select_related("academy", "plan")

    def apply_filters(self, qs, data):
        if q := data.get("q"):
            qs = qs.filter(
                Q(academy__name__icontains=q)
                | Q(payment_reference__icontains=q)
                | Q(number__icontains=q)
            )
        if status := data.get("status"):
            qs = qs.filter(status=status)
        return qs


class InvoiceDetailView(SuperAdminMixin, DetailView):
    section = "invoices"
    template_name = "adminpanel/invoice.html"
    context_object_name = "invoice"
    slug_field = slug_url_kwarg = "public_id"
    queryset = PlatformInvoice.objects.select_related("academy", "plan")

    def get_context_data(self, **kwargs):
        return super().get_context_data(half_rate=self.object.gst_rate / 2, **kwargs)


class InvoiceAction(ActionView):
    section = "invoices"

    @cached_property
    def invoice(self):
        return get_object_or_404(
            PlatformInvoice.objects.select_related("academy"), public_id=self.kwargs["public_id"]
        )

    def get_back_url(self):
        return reverse("adminpanel:invoice", args=[self.kwargs["public_id"]])


class MarkPaidView(InvoiceAction):
    title = "Mark as paid"
    form_class = forms.MarkPaidForm
    success = "Payment recorded."

    @property
    def message(self):
        i = self.invoice
        return (
            f"{i.number}, {i.currency} {i.total} from {i.academy.name}. "
            "If the academy is on trial, its plan starts when the trial ends."
        )

    def get_initial(self):
        return {"paid_on": timezone.localdate()}

    def perform(self, data):
        services.mark_invoice_paid(
            self.invoice,
            actor=self.request.user,
            account=data["account"],
            paid_on=data["paid_on"],
            reference=data["reference"],
        )


class VoidInvoiceView(InvoiceAction):
    title = "Void invoice"
    message = "The invoice stays on record but can no longer be paid."
    form_class = forms.SensitiveForm
    danger = True
    success = "Invoice voided."

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "user": self.request.user}

    def perform(self, data):
        services.void_invoice(self.invoice, actor=self.request.user, reason=data["reason"])
