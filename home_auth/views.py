from django.conf import settings
from django.contrib.auth import views as auth_views
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.views.generic import FormView, TemplateView

from common import audit
from common.exceptions import BusinessError
from home_auth import services
from home_auth.forms import ForgotPasswordForm, StyledSetPasswordForm


def home(request):
    return redirect("adminpanel:dashboard")


class ForgotPasswordView(FormView):
    """Always shows the same page, so it never reveals whether an account exists."""

    template_name = "account/forgot.html"
    form_class = ForgotPasswordForm
    success_url = reverse_lazy("home_auth:password_reset_done")

    def form_valid(self, form):
        ip = self.request.META.get("REMOTE_ADDR")
        services.request_password_reset(form.cleaned_data["email"], ip)
        return super().form_valid(form)


class ForgotPasswordDoneView(TemplateView):
    template_name = "account/message.html"
    extra_context = {
        "title": "Check your email",
        "message": "If an account uses that address, a reset link is on its way. "
        "It works for 30 minutes.",
    }


class ResetPasswordView(auth_views.PasswordResetConfirmView):
    template_name = "account/set_password.html"
    form_class = StyledSetPasswordForm
    success_url = reverse_lazy("home_auth:password_reset_complete")
    extra_context = {"heading": "Choose a new password", "button": "Save password"}

    def form_valid(self, form):
        response = super().form_valid(form)
        audit.record("user.password_reset", self.user, actor=self.user)
        return response


class ResetPasswordCompleteView(TemplateView):
    template_name = "account/message.html"
    extra_context = {
        "title": "Password updated",
        "message": "Your new password is ready to use.",
    }


def accept_invite(request, token):
    try:
        membership = services.membership_from_invite(token)
        user, academy = membership.user, membership.academy
        needs_password = not user.has_usable_password()
        form = None
        if needs_password:
            form = StyledSetPasswordForm(user, request.POST or None)
        if request.method == "POST" and (form is None or form.is_valid()):
            password = form.cleaned_data["new_password1"] if form else None
            services.accept_invite(token, password)
            return render(
                request,
                "account/message.html",
                {
                    "title": f"Welcome to {academy.name}",
                    "message": "Your account is active. "
                    f"Sign in at {settings.WEB_URL} with {user.email}.",
                },
            )
    except BusinessError as exc:
        return render(
            request,
            "account/message.html",
            {"title": "Invite unavailable", "message": f"{exc} Ask for a new invite."},
            status=410,
        )
    return render(request, "account/invite.html", {"form": form, "membership": membership})
