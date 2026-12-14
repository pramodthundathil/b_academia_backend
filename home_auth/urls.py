from django.urls import path

from home_auth import views

app_name = "home_auth"

urlpatterns = [
    path("", views.home, name="home"),
    path("invite/<str:token>/", views.accept_invite, name="invite"),
    path("account/forgot/", views.ForgotPasswordView.as_view(), name="password_reset"),
    path(
        "account/forgot/sent/", views.ForgotPasswordDoneView.as_view(), name="password_reset_done"
    ),
    path(
        "account/reset/<uidb64>/<token>/",
        views.ResetPasswordView.as_view(),
        name="password_reset_confirm",
    ),
    path(
        "account/reset/done/",
        views.ResetPasswordCompleteView.as_view(),
        name="password_reset_complete",
    ),
]
