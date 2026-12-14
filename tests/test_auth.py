import re
from datetime import timedelta

import pytest
from django.core import mail
from django.db import IntegrityError
from django.urls import reverse
from django.utils import timezone

from home_auth.models import LoginHistory, User
from tests.conftest import PASSWORD

LOGIN = "/panel/login/"


def login(client, email="boss@example.com", password=PASSWORD):
    return client.post(LOGIN, {"username": email, "password": password})


def test_custom_user():
    assert User.USERNAME_FIELD == "email" and not hasattr(User, "username")


def test_superuser_is_platform_admin(admin):
    assert admin.is_platform_admin and admin.is_staff


def test_email_is_case_insensitive(client, admin):
    assert login(client, "BOSS@Example.com").status_code == 302
    with pytest.raises(IntegrityError):
        User.objects.create_user("Boss@example.com", full_name="Dup")


def test_non_admin_cannot_use_panel_login(client, db):
    User.objects.create_user("s@example.com", PASSWORD, full_name="S")
    assert login(client, "s@example.com").status_code == 200
    assert "_auth_user_id" not in client.session


def test_lockout_and_recovery(client, admin):
    for _ in range(5):
        login(client, password="wrong")
    assert b"15 minutes" in login(client).content  # right password, still locked
    assert LoginHistory.objects.filter(success=False).count() == 5
    LoginHistory.objects.update(created_at=timezone.now() - timedelta(minutes=16))
    assert login(client).status_code == 302


def test_idle_session_is_signed_out(panel):
    panel.get("/panel/")
    session = panel.session
    session["last_seen"] -= 31 * 60
    session.save()
    assert panel.get("/panel/").status_code == 302


def test_password_reset_flow(client, admin, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        client.post(reverse("home_auth:password_reset"), {"email": "boss@example.com"})
        client.post(reverse("home_auth:password_reset"), {"email": "nobody@example.com"})
    assert len(mail.outbox) == 1
    path = re.search(r"http://testserver(/account/reset/\S+)", mail.outbox[0].body).group(1)
    form = client.get(path, follow=True)
    new = "Another-pass-456"
    target = form.redirect_chain[-1][0]
    client.post(target, {"new_password1": new, "new_password2": new})
    admin.refresh_from_db()
    assert admin.check_password(new)
    assert b"Link expired" in client.get(path, follow=True).content


def test_reset_is_rate_limited(client, admin, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        for _ in range(6):
            client.post(reverse("home_auth:password_reset"), {"email": "boss@example.com"})
    assert len(mail.outbox) == 3


def test_health_and_root(client, db):
    assert client.get("/health/").json() == {"status": "ok"}
    assert client.get("/").status_code == 302
