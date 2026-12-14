from django import forms
from django.contrib.auth.forms import AuthenticationForm, SetPasswordForm

from common.forms import StyledFormMixin


class PanelLoginForm(StyledFormMixin, AuthenticationForm):
    error_messages = {
        "invalid_login": "That email and password do not match. Check both and try again.",
        "inactive": "That email and password do not match. Check both and try again.",
        "locked": "Too many failed attempts. Wait 15 minutes, then try again.",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["username"].label = "Email"
        self.fields["username"].widget = forms.EmailInput(
            attrs={"class": "input", "autofocus": True, "autocomplete": "username"}
        )

    def get_invalid_login_error(self):
        if getattr(self.request, "login_locked", False):
            return forms.ValidationError(self.error_messages["locked"], code="locked")
        return super().get_invalid_login_error()

    def confirm_login_allowed(self, user):
        super().confirm_login_allowed(user)
        if not user.is_platform_admin:
            raise self.get_invalid_login_error()


class ForgotPasswordForm(StyledFormMixin, forms.Form):
    email = forms.EmailField(widget=forms.EmailInput(attrs={"autocomplete": "email"}))


class StyledSetPasswordForm(StyledFormMixin, SetPasswordForm):
    pass
