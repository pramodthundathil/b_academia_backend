from django.contrib.auth import views as auth_views
from django.shortcuts import redirect

from home_auth.forms import PanelLoginForm


class LoginView(auth_views.LoginView):
    template_name = "adminpanel/login.html"
    form_class = PanelLoginForm

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and request.user.is_platform_admin:
            return redirect("adminpanel:dashboard")
        return super().dispatch(request, *args, **kwargs)
