from django.core.paginator import Paginator
from django.db.models import Prefetch, Q
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils.functional import cached_property
from django.views.generic import DetailView

from adminpanel import forms
from adminpanel.mixins import ActionView, PanelListView, SuperAdminMixin
from home_auth import services
from home_auth.models import LoginHistory, User
from rbac.models import Membership


def _memberships():
    qs = Membership.objects.all_tenants().select_related("academy", "role")
    return Prefetch("memberships", queryset=qs, to_attr="all_memberships")


class UserListView(PanelListView):
    section = "users"
    title = "Users"
    table_template = "adminpanel/tables/users.html"
    filter_class = forms.UserFilter
    sortable = {
        "name": "full_name",
        "email": "email",
        "login": "last_login",
        "created": "created_at",
    }

    def base_queryset(self):
        return User.objects.prefetch_related(_memberships())

    def apply_filters(self, qs, data):
        if q := data.get("q"):
            qs = qs.filter(
                Q(full_name__icontains=q) | Q(email__icontains=q) | Q(phone__icontains=q)
            )
        if kind := data.get("kind"):
            qs = qs.filter(is_platform_admin=kind == "platform")
        if state := data.get("state"):
            qs = qs.filter(is_active=state == "active")
        return qs


class UserDetailView(SuperAdminMixin, DetailView):
    section = "users"
    template_name = "adminpanel/user_detail.html"
    context_object_name = "person"
    slug_field = slug_url_kwarg = "public_id"

    def get_queryset(self):
        return User.objects.prefetch_related(_memberships())

    def get_context_data(self, **kwargs):
        logins = LoginHistory.objects.filter(user=self.object)
        page = Paginator(logins, 10).get_page(self.request.GET.get("page"))
        return super().get_context_data(
            page_obj=page,
            object_list=page.object_list,
            page_query="",
            page_range=page.paginator.get_elided_page_range(page.number, on_each_side=1, on_ends=1),
            **kwargs,
        )


class UserAction(ActionView):
    section = "users"
    form_class = forms.SensitiveForm
    danger = True

    @cached_property
    def person(self):
        return get_object_or_404(User, public_id=self.kwargs["public_id"])

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "user": self.request.user}

    def get_back_url(self):
        return reverse("adminpanel:user", args=[self.kwargs["public_id"]])


class LockUserView(UserAction):
    title = "Lock account"
    message = "They are signed out and cannot sign in to any academy until you unlock them."
    success = "Account locked."

    def perform(self, data):
        services.set_user_active(self.person, False, actor=self.request.user, reason=data["reason"])


class UnlockUserView(UserAction):
    title = "Unlock account"
    message = "They can sign in again straight away."
    danger = False
    success = "Account unlocked."

    def perform(self, data):
        services.set_user_active(self.person, True, actor=self.request.user, reason=data["reason"])


class ForceResetView(UserAction):
    title = "Force password reset"
    message = "Their current password stops working, and they are emailed a reset link."
    success = "Password reset link sent."

    def perform(self, data):
        services.force_password_reset(self.person, actor=self.request.user, reason=data["reason"])
