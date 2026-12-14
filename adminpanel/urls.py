from django.contrib.auth.views import LogoutView
from django.urls import path

from adminpanel.views import academies, accounting, auth, billing, dashboard, system, users

app_name = "adminpanel"
ACADEMY = "academies/<uuid:public_id>/"
INVOICE = "invoices/<uuid:public_id>/"
ENTRY = "accounting/entries/<uuid:public_id>/"
USER = "users/<uuid:public_id>/"

urlpatterns = [
    path("login/", auth.LoginView.as_view(), name="login"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("", dashboard.DashboardView.as_view(), name="dashboard"),
    path("academies/", academies.AcademyListView.as_view(), name="academies"),
    path("academies/new/", academies.AcademyCreateView.as_view(), name="academy_new"),
    path(ACADEMY, academies.AcademyDetailView.as_view(), name="academy"),
    path(ACADEMY + "edit/", academies.AcademyEditView.as_view(), name="academy_edit"),
    path(ACADEMY + "suspend/", academies.SuspendView.as_view(), name="academy_suspend"),
    path(ACADEMY + "reactivate/", academies.ReactivateView.as_view(), name="academy_reactivate"),
    path(ACADEMY + "cancel/", academies.CancelView.as_view(), name="academy_cancel"),
    path(
        ACADEMY + "extend-trial/", academies.ExtendTrialView.as_view(), name="academy_extend_trial"
    ),
    path(ACADEMY + "change-plan/", academies.ChangePlanView.as_view(), name="academy_change_plan"),
    path(ACADEMY + "discount/", academies.SetDiscountView.as_view(), name="academy_discount"),
    path(ACADEMY + "issue-invoice/", academies.IssueInvoiceView.as_view(), name="academy_invoice"),
    path(
        ACADEMY + "resend-invite/",
        academies.ResendInviteView.as_view(),
        name="academy_resend_invite",
    ),
    path(ACADEMY + "reset-admin/", academies.AdminResetView.as_view(), name="academy_reset_admin"),
    path("plans/", billing.PlanListView.as_view(), name="plans"),
    path("plans/new/", billing.PlanCreateView.as_view(), name="plan_new"),
    path("plans/<uuid:public_id>/", billing.PlanEditView.as_view(), name="plan"),
    path("discounts/", billing.DiscountListView.as_view(), name="discounts"),
    path("discounts/new/", billing.DiscountCreateView.as_view(), name="discount_new"),
    path("discounts/<uuid:public_id>/", billing.DiscountEditView.as_view(), name="discount"),
    path("billing-settings/", billing.BillingSettingsView.as_view(), name="billing_settings"),
    path("accounting/", accounting.OverviewView.as_view(), name="accounting"),
    path("accounting/gst/", accounting.GstReportView.as_view(), name="gst"),
    path("accounting/entries/", accounting.EntryListView.as_view(), name="entries"),
    path("accounting/entries/new/", accounting.EntryCreateView.as_view(), name="entry_new"),
    path(ENTRY, accounting.EntryEditView.as_view(), name="entry"),
    path(ENTRY + "void/", accounting.VoidEntryView.as_view(), name="entry_void"),
    path("accounting/accounts/", accounting.AccountListView.as_view(), name="accounts"),
    path("accounting/accounts/new/", accounting.AccountCreateView.as_view(), name="account_new"),
    path(
        "accounting/accounts/<uuid:public_id>/",
        accounting.AccountEditView.as_view(),
        name="account",
    ),
    path("accounting/categories/", accounting.CategoryListView.as_view(), name="categories"),
    path(
        "accounting/categories/new/", accounting.CategoryCreateView.as_view(), name="category_new"
    ),
    path(
        "accounting/categories/<uuid:public_id>/",
        accounting.CategoryEditView.as_view(),
        name="category",
    ),
    path("subscriptions/", billing.SubscriptionListView.as_view(), name="subscriptions"),
    path("invoices/", billing.InvoiceListView.as_view(), name="invoices"),
    path(INVOICE, billing.InvoiceDetailView.as_view(), name="invoice"),
    path(INVOICE + "paid/", billing.MarkPaidView.as_view(), name="invoice_paid"),
    path(INVOICE + "void/", billing.VoidInvoiceView.as_view(), name="invoice_void"),
    path("users/", users.UserListView.as_view(), name="users"),
    path(USER, users.UserDetailView.as_view(), name="user"),
    path(USER + "lock/", users.LockUserView.as_view(), name="user_lock"),
    path(USER + "unlock/", users.UnlockUserView.as_view(), name="user_unlock"),
    path(USER + "reset/", users.ForceResetView.as_view(), name="user_reset"),
    path("announcements/", system.AnnouncementListView.as_view(), name="announcements"),
    path("announcements/new/", system.AnnouncementCreateView.as_view(), name="announcement_new"),
    path("audit/", system.AuditListView.as_view(), name="audit"),
    path("system/", system.SystemView.as_view(), name="system"),
]
