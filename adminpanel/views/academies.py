from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.functional import cached_property
from django.views.generic import CreateView, DetailView, UpdateView

from adminpanel import forms
from adminpanel.mixins import ActionView, PanelListView, SuperAdminMixin
from common.exceptions import BusinessError
from common.models import AuditLog
from rbac.models import Membership
from tenants import billing, selectors, services
from tenants.models import Academy, BillingSettings


class AcademyListView(PanelListView):
    section = "academies"
    title = "Academies"
    table_template = "adminpanel/tables/academies.html"
    filter_class = forms.AcademyFilter
    sortable = {
        "name": "name",
        "status": "status",
        "created": "created_at",
        "plan": "subscription__plan__name",
    }
    csv_columns = [
        ("Name", lambda a: a.name),
        ("Web address", lambda a: a.web_address),
        ("Status", lambda a: a.get_status_display()),
        ("Plan", lambda a: str(a.subscription.plan_price)),
        ("Admin", lambda a: a.owner.full_name),
        ("Admin email", lambda a: a.owner.email),
        ("Country", lambda a: a.country),
        ("Trial ends", lambda a: a.subscription.trial_ends_at),
        ("Paid until", lambda a: a.subscription.current_period_end),
        ("Created", lambda a: a.created_at),
    ]

    def base_queryset(self):
        return selectors.academies_with_plan()

    def apply_filters(self, qs, data):
        if q := data.get("q"):
            qs = qs.filter(
                Q(name__icontains=q)
                | Q(slug__icontains=q)
                | Q(owner__email__icontains=q)
                | Q(owner__full_name__icontains=q)
            )
        if status := data.get("status"):
            qs = qs.filter(status=status)
        if plan := data.get("plan"):
            qs = qs.filter(subscription__plan=plan)
        if country := data.get("country"):
            qs = qs.filter(country__icontains=country)
        return qs

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            primary_url=reverse("adminpanel:academy_new"), primary_label="Add academy", **kwargs
        )


class AcademyCreateView(SuperAdminMixin, CreateView):
    section = "academies"
    template_name = "adminpanel/academy_onboard.html"
    form_class = forms.OnboardForm

    def form_valid(self, form):
        data = form.cleaned_data
        try:
            academy = services.onboard_academy(
                actor=self.request.user,
                academy=form.instance,
                **{k: data[k] for k in (*form.PLAN_KEYS, *form.ADMIN_KEYS)},
            )
        except BusinessError as exc:
            form.add_error(None, str(exc))
            return self.form_invalid(form)
        messages.success(
            self.request, f"{academy.name} is on trial. Invite sent to {data['admin_email']}."
        )
        return redirect("adminpanel:academy", academy.public_id)


class AcademyEditView(SuperAdminMixin, UpdateView):
    section = "academies"
    template_name = "adminpanel/form.html"
    form_class = forms.AcademyForm
    model = Academy
    slug_field = slug_url_kwarg = "public_id"

    def form_valid(self, form):
        services.update_academy(form.instance, actor=self.request.user)
        messages.success(self.request, "Changes saved.")
        return redirect("adminpanel:academy", self.object.public_id)

    def get_context_data(self, **kwargs):
        # The bound form may hold unsaved edits, so titles use the stored values.
        return super().get_context_data(
            title="Edit academy",
            parent_label="Academies",
            parent_url=reverse("adminpanel:academies"),
            back_url=reverse("adminpanel:academy", args=[self.kwargs["public_id"]]),
            **kwargs,
        )


class AcademyDetailView(SuperAdminMixin, DetailView):
    section = "academies"
    template_name = "adminpanel/academy_detail.html"
    context_object_name = "academy"
    slug_field = slug_url_kwarg = "public_id"
    TABS = {
        "overview": "Overview",
        "users": "Users",
        "invoices": "Invoices",
        "audit": "Audit",
    }

    def get_queryset(self):
        return selectors.academies_with_plan().select_related("branding")

    def get_context_data(self, **kwargs):
        academy = self.object
        tab = self.request.GET.get("tab")
        tab = tab if tab in self.TABS else "overview"
        ctx = super().get_context_data(tab=tab, tabs=self.TABS, sub=academy.subscription, **kwargs)
        # Only the open tab's data is queried.
        if tab == "overview":
            ctx["usage"] = selectors.usage_vs_limits(academy, academy.subscription.plan)
            ctx["owner_membership"] = (
                Membership.objects.all_tenants().filter(academy=academy, user=academy.owner).first()
            )
            ctx["open_invoice"] = academy.invoices.filter(status="pending").first()
            config = BillingSettings.load()
            ctx["config"] = config
            ctx["bill"] = billing.quote(academy, academy.subscription, config)
            return ctx
        rows = {
            "users": lambda: (
                Membership.objects.all_tenants()
                .filter(academy=academy)
                .select_related("user", "role")
                .order_by("-created_at", "-id")
            ),
            "invoices": lambda: academy.invoices.select_related("plan", "academy"),
            "audit": lambda: AuditLog.objects.filter(academy=academy).select_related(
                "actor", "academy"
            ),
        }[tab]()
        page = Paginator(rows, PanelListView.paginate_by).get_page(self.request.GET.get("page"))
        ctx.update(
            page_obj=page,
            object_list=page.object_list,
            page_query=f"tab={tab}",
            page_range=page.paginator.get_elided_page_range(page.number, on_each_side=1, on_ends=1),
        )
        return ctx


class AcademyAction(ActionView):
    section = "academies"

    @cached_property
    def academy(self):
        return get_object_or_404(
            selectors.academies_with_plan(), public_id=self.kwargs["public_id"]
        )

    def get_back_url(self):
        return reverse("adminpanel:academy", args=[self.kwargs["public_id"]])

    @property
    def message(self):
        return self.describe.format(name=self.academy.name)

    describe = ""


class SensitiveAcademyAction(AcademyAction):
    form_class = forms.SensitiveForm
    danger = True

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "user": self.request.user}


class SuspendView(SensitiveAcademyAction):
    title = "Suspend academy"
    describe = "{name} loses access until you reactivate it. Its data is kept."
    success = "Academy suspended."

    def perform(self, data):
        services.suspend_academy(self.academy, actor=self.request.user, reason=data["reason"])


class CancelView(SensitiveAcademyAction):
    title = "Cancel academy"
    describe = "This ends {name}'s subscription for good and voids its open invoice."
    success = "Academy cancelled."

    def perform(self, data):
        services.cancel_academy(self.academy, actor=self.request.user, reason=data["reason"])


class ReactivateView(AcademyAction):
    title = "Reactivate academy"
    describe = "{name} gets full access back immediately."
    form_class = forms.ReasonForm
    success = "Academy reactivated."

    def perform(self, data):
        services.reactivate_academy(self.academy, actor=self.request.user, reason=data["reason"])


class ExtendTrialView(AcademyAction):
    title = "Extend trial"
    describe = "Give {name} more trial days. If the trial ended, they count from today."
    form_class = forms.ExtendTrialForm
    success = "Trial extended."

    def perform(self, data):
        services.extend_trial(
            self.academy, data["days"], actor=self.request.user, reason=data["reason"]
        )


class ChangePlanView(AcademyAction):
    title = "Change plan"
    describe = "New limits apply to {name} now. The new price starts with the next invoice."
    form_class = forms.ChangePlanForm
    success = "Plan changed."

    def get_initial(self):
        return {"plan_price": self.academy.subscription.plan_price_id}

    def perform(self, data):
        services.change_plan(
            self.academy, data["plan_price"], actor=self.request.user, reason=data["reason"]
        )


class SetDiscountView(AcademyAction):
    title = "Set discount"
    describe = "Applies to {name} from the next invoice."
    form_class = forms.SetDiscountForm
    success = "Discount updated."

    def get_initial(self):
        return {"discount": self.academy.subscription.discount_id}

    def perform(self, data):
        services.set_discount(
            self.academy, data["discount"], actor=self.request.user, reason=data["reason"]
        )


class IssueInvoiceView(AcademyAction):
    title = "Issue invoice"
    form_class = forms.EmptyForm
    success = "GST invoice issued and emailed."

    @property
    def message(self):
        sub = self.academy.subscription
        bill = billing.quote(self.academy, sub, BillingSettings.load())
        off = f" less {bill.discount:,.2f} discount" if bill.discount else ""
        return (
            f"{sub.plan_price}{off}. Taxable value {bill.gst.taxable:,.2f}, "
            f"GST {bill.gst.tax:,.2f}, total {bill.gst.total:,.2f}."
        )

    def perform(self, data):
        services.issue_invoice(self.academy, actor=self.request.user)


class ResendInviteView(AcademyAction):
    title = "Resend invite"
    describe = "Email a new invite link to {name}'s admin."
    form_class = forms.EmptyForm
    success = "Invite sent."

    def perform(self, data):
        services.resend_invite(self.academy, actor=self.request.user)


class AdminResetView(AcademyAction):
    title = "Send password reset"
    describe = "Email a 30-minute password reset link to {name}'s admin."
    form_class = forms.EmptyForm
    success = "Password reset link sent."

    def perform(self, data):
        services.send_admin_password_reset(self.academy, actor=self.request.user)
