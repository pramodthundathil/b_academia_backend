from zoneinfo import available_timezones

from django import forms
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from accounting.models import Account, Category, Entry, Kind
from common.forms import StyledFormMixin
from home_auth.models import User, UserManager
from tenants.models import (
    Academy,
    AcademySubscription,
    BillingSettings,
    Discount,
    PlanPrice,
    PlatformInvoice,
    PlatformPlan,
)

TIMEZONES = sorted(tz for tz in available_timezones() if "/" in tz and not tz.startswith("Etc"))
ANY = ("", "All")


def check_gstin_state(form, gstin, state):
    if gstin and state and gstin[:2] != state:
        form.add_error("gstin", "This GSTIN belongs to a different state.")


def available_prices():
    return PlanPrice.objects.filter(is_active=True, plan__is_active=True).select_related("plan")


def available_discounts():
    today = timezone.localdate()
    return Discount.objects.filter(is_active=True).exclude(valid_until__lt=today)


class AcademyForm(StyledFormMixin, forms.ModelForm):
    class Meta:
        model = Academy
        fields = [
            "name", "slug", "country", "timezone", "currency", "custom_domain",
            "legal_name", "gstin", "billing_address", "state",
        ]  # fmt: skip
        widgets = {"billing_address": forms.Textarea(attrs={"rows": 3})}
        help_texts = {"slug": f"Students will visit this address: name.{settings.PLATFORM_DOMAIN}"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        tz = self.fields["timezone"]
        tz.widget = forms.Select(
            attrs={"class": "input"}, choices=[(t, t.replace("_", " ")) for t in TIMEZONES]
        )

    def clean_slug(self):
        return self.cleaned_data["slug"].lower()

    def clean(self):
        data = super().clean()
        state, gstin = data.get("state"), data.get("gstin")
        if (data.get("country") or "").strip().lower() == "india" and not state:
            self.add_error("state", "Choose a state. GST depends on it.")
        check_gstin_state(self, gstin, state)
        return data


class OnboardForm(AcademyForm):
    plan_price = forms.ModelChoiceField(
        PlanPrice.objects.none(), label="Plan", empty_label="Choose a plan"
    )
    discount = forms.ModelChoiceField(
        Discount.objects.none(), required=False, empty_label="No discount"
    )
    trial_days = forms.IntegerField(
        min_value=1, max_value=365, initial=settings.TRIAL_DAYS, label="Trial length (days)"
    )
    admin_name = forms.CharField(max_length=150, label="Full name")
    admin_email = forms.EmailField(
        label="Email", help_text="We email an invite so they can set their own password."
    )
    admin_phone = forms.CharField(max_length=20, required=False, label="Phone (optional)")

    ACADEMY_KEYS = ["name", "slug", "country", "timezone", "currency", "custom_domain"]
    BILLING_KEYS = ["legal_name", "gstin", "state", "billing_address"]
    PLAN_KEYS = ["plan_price", "discount", "trial_days"]
    ADMIN_KEYS = ["admin_name", "admin_email", "admin_phone"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["plan_price"].queryset = available_prices()
        self.fields["discount"].queryset = available_discounts()

    def sections(self):
        return [
            ("Academy", "The institute you are onboarding.", [self[k] for k in self.ACADEMY_KEYS]),
            ("GST details", "Printed on their bills.", [self[k] for k in self.BILLING_KEYS]),
            ("Plan and trial", "The trial starts today.", [self[k] for k in self.PLAN_KEYS]),
            ("First Academy Admin", "The person who runs it.", [self[k] for k in self.ADMIN_KEYS]),
        ]

    def clean_admin_email(self):
        return UserManager.clean_email(self.cleaned_data["admin_email"])

    def clean(self):
        data = super().clean()
        phone, email = data.get("admin_phone"), data.get("admin_email")
        if phone and User.objects.filter(phone=phone).exclude(email=email).exists():
            self.add_error("admin_phone", "That phone number belongs to another user.")
        return data


class PlanForm(StyledFormMixin, forms.ModelForm):
    class Meta:
        model = PlatformPlan
        fields = [
            "name", "code", "max_students", "max_trainers", "storage_gb", "live_hours_month",
            "transaction_fee_percent", "is_active",
        ]  # fmt: skip
        help_texts = {"is_active": "Inactive plans cannot be chosen for new academies."}


class PlanPriceForm(StyledFormMixin, forms.ModelForm):
    class Meta:
        model = PlanPrice
        fields = ["months", "amount", "is_active"]


class BasePlanPriceFormSet(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        rows = [f.cleaned_data for f in self.forms if f.cleaned_data]
        if not any(row.get("is_active") for row in rows):
            raise forms.ValidationError("Add at least one available price.")


PlanPriceFormSet = forms.inlineformset_factory(
    PlatformPlan,
    PlanPrice,
    form=PlanPriceForm,
    formset=BasePlanPriceFormSet,
    extra=1,
    max_num=12,
    validate_max=True,
    can_delete=False,
)


class DiscountForm(StyledFormMixin, forms.ModelForm):
    class Meta:
        model = Discount
        fields = ["name", "type", "value", "invoices", "valid_until", "is_active"]
        widgets = {"valid_until": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")}


class BillingSettingsForm(StyledFormMixin, forms.ModelForm):
    class Meta:
        model = BillingSettings
        fields = [
            "legal_name", "gstin", "address", "state", "gst_rate", "prices_include_gst",
            "sac_code", "invoice_prefix", "payment_details",
        ]  # fmt: skip
        widgets = {
            "address": forms.Textarea(attrs={"rows": 3}),
            "payment_details": forms.Textarea(attrs={"rows": 3}),
        }

    def clean(self):
        data = super().clean()
        check_gstin_state(self, data.get("gstin"), data.get("state"))
        return data


# --- accounting ---------------------------------------------------------------
class EntryForm(StyledFormMixin, forms.ModelForm):
    class Meta:
        model = Entry
        fields = ["date", "category", "party", "account", "amount", "tax", "reference", "note"]
        widgets = {"date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Subscription income comes only from paid invoices, so it is never counted twice.
        categories = Category.objects.filter(code=None)
        accounts = Account.objects.all()
        if self.instance.pk:
            self.fields["category"].queryset = categories.filter(
                Q(is_active=True) | Q(pk=self.instance.category_id)
            )
            self.fields["account"].queryset = accounts.filter(
                Q(is_active=True) | Q(pk=self.instance.account_id)
            )
        else:
            self.fields["category"].queryset = categories.filter(is_active=True)
            self.fields["account"].queryset = accounts.filter(is_active=True)
            self.fields["date"].initial = timezone.localdate()


class AccountForm(StyledFormMixin, forms.ModelForm):
    class Meta:
        model = Account
        fields = ["name", "opening_balance", "is_active"]


class CategoryForm(StyledFormMixin, forms.ModelForm):
    class Meta:
        model = Category
        fields = ["name", "kind", "counts_in_profit", "is_active"]


# --- action forms (shown in the confirm dialog) ------------------------------
class EmptyForm(forms.Form):
    pass


class ReasonForm(StyledFormMixin, forms.Form):
    reason = forms.CharField(
        max_length=500,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Saved in the audit log.",
    )


class SensitiveForm(ReasonForm):
    """For destructive actions: needs a reason and the Super Admin's own password."""

    password = forms.CharField(
        label="Your password",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}),
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user

    def clean_password(self):
        value = self.cleaned_data["password"]
        if not self.user.check_password(value):
            raise forms.ValidationError("That password is not correct.")
        return value


class ExtendTrialForm(ReasonForm):
    days = forms.IntegerField(min_value=1, max_value=365, initial=15, label="Days to add")
    field_order = ["days", "reason"]


class ChangePlanForm(ReasonForm):
    plan_price = forms.ModelChoiceField(PlanPrice.objects.none(), label="Plan", empty_label=None)
    field_order = ["plan_price", "reason"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["plan_price"].queryset = available_prices()


class SetDiscountForm(ReasonForm):
    discount = forms.ModelChoiceField(
        Discount.objects.none(), required=False, empty_label="No discount"
    )
    field_order = ["discount", "reason"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["discount"].queryset = available_discounts()


class MarkPaidForm(StyledFormMixin, forms.Form):
    paid_on = forms.DateField(
        label="Payment date", widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
    )
    account = forms.ModelChoiceField(
        Account.objects.filter(is_active=True), label="Received in", empty_label=None
    )
    reference = forms.CharField(
        max_length=120, label="Payment reference", help_text="Bank, UPI or receipt number."
    )

    def clean_paid_on(self):
        value = self.cleaned_data["paid_on"]
        if value > timezone.localdate():
            raise forms.ValidationError("The payment date cannot be in the future.")
        return value


class BroadcastForm(StyledFormMixin, forms.Form):
    subject = forms.CharField(max_length=150)
    body = forms.CharField(widget=forms.Textarea(attrs={"rows": 8}), label="Message")
    status = forms.ChoiceField(
        required=False,
        label="Academy status",
        choices=[ANY, *[c for c in Academy.Status.choices if c[0] != "cancelled"]],
    )
    plan = forms.ModelChoiceField(PlatformPlan.objects.all(), required=False, empty_label="All")


# --- list filters -------------------------------------------------------------
class SearchForm(StyledFormMixin, forms.Form):
    q = forms.CharField(required=False, label="Search")


class AcademyFilter(SearchForm):
    status = forms.ChoiceField(required=False, choices=[ANY, *Academy.Status.choices])
    plan = forms.ModelChoiceField(PlatformPlan.objects.all(), required=False, empty_label="All")
    country = forms.CharField(required=False)


class SubscriptionFilter(SearchForm):
    status = forms.ChoiceField(required=False, choices=[ANY, *AcademySubscription.Status.choices])
    plan = forms.ModelChoiceField(PlatformPlan.objects.all(), required=False, empty_label="All")


class InvoiceFilter(SearchForm):
    status = forms.ChoiceField(required=False, choices=[ANY, *PlatformInvoice.Status.choices])


class UserFilter(SearchForm):
    kind = forms.ChoiceField(
        required=False,
        label="Type",
        choices=[ANY, ("platform", "Super Admin"), ("academy", "Academy user")],
    )
    state = forms.ChoiceField(
        required=False, label="Account", choices=[ANY, ("active", "Active"), ("locked", "Locked")]
    )


class AuditFilter(SearchForm):
    action = forms.CharField(required=False, label="Action starts with")
    date_from = forms.DateField(
        required=False, label="From", widget=forms.DateInput(attrs={"type": "date"})
    )
    date_to = forms.DateField(
        required=False, label="To", widget=forms.DateInput(attrs={"type": "date"})
    )


class DateRangeForm(StyledFormMixin, forms.Form):
    date_from = forms.DateField(
        required=False,
        label="From",
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )
    date_to = forms.DateField(
        required=False,
        label="To",
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )


class EntryFilter(SearchForm, DateRangeForm):
    field_order = ["q", "kind", "category", "account", "date_from", "date_to"]
    kind = forms.ChoiceField(required=False, label="Type", choices=[ANY, *Kind.choices])
    category = forms.ModelChoiceField(Category.objects.all(), required=False, empty_label="All")
    account = forms.ModelChoiceField(Account.objects.all(), required=False, empty_label="All")


class GstFilter(SearchForm, DateRangeForm):
    field_order = ["q", "date_from", "date_to"]
