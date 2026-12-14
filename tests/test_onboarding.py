from datetime import timedelta

import pytest
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from common.context import tenant_context
from common.exceptions import LimitExceeded
from common.models import AuditLog
from home_auth.models import User
from home_auth.services import build_invite_url
from rbac.models import Membership, Role
from tenants.models import Academy, PlatformPlan, UsageCounter
from tenants.services import check_limit
from tests.conftest import PASSWORD


def form_data(plan, **extra):
    return {
        "name": "Bright Minds",
        "slug": "bright-minds",
        "country": "India",
        "timezone": "Asia/Kolkata",
        "currency": "INR",
        "state": "32",
        "plan_price": plan.prices.get(months=12).pk,
        "trial_days": 30,
        "admin_name": "Anita Rao",
        "admin_email": "Anita@Example.com",
        **extra,
    }


def test_onboarding_creates_everything(panel, plan, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        response = panel.post(reverse("adminpanel:academy_new"), form_data(plan))
    academy = Academy.objects.get()
    assert response.status_code == 302
    assert academy.status == "trial" and academy.subscription.trial_days_left == 30
    assert academy.owner.email == "anita@example.com"
    roles = Role.objects.all_tenants().filter(academy=academy)
    assert set(roles.values_list("base_type", flat=True)) == {
        "academy_admin",
        "staff",
        "trainer",
        "student",
    }
    assert roles.get(base_type="academy_admin").permissions.count() > 50
    assert roles.get(base_type="student").permissions.count() == 0
    assert AuditLog.objects.filter(action="academy.created", academy=academy).exists()
    assert mail.outbox[0].to == ["anita@example.com"] and "/invite/" in mail.outbox[0].body


@pytest.mark.parametrize("slug", ["admin", "UP CASE", "a", "-bad-"])
def test_bad_slugs_are_rejected(panel, plan, slug):
    response = panel.post(reverse("adminpanel:academy_new"), form_data(plan, slug=slug))
    assert response.status_code == 200 and not Academy.objects.exists()


def test_duplicate_slug_is_rejected(panel, plan, academy):
    response = panel.post(reverse("adminpanel:academy_new"), form_data(plan, slug=academy.slug))
    assert "slug" in response.context["form"].errors


def test_invite_sets_password_once(client, academy):
    member = Membership.objects.all_tenants().get(academy=academy)
    path = build_invite_url(member).removeprefix("http://testserver")
    assert client.get(path).status_code == 200
    data = {"new_password1": PASSWORD, "new_password2": PASSWORD}
    assert client.post(path, data).status_code == 200
    member.refresh_from_db()
    assert member.status == "active" and member.joined_at
    assert User.objects.get(pk=member.user_id).check_password(PASSWORD)
    assert client.post(path, data).status_code == 410


def test_weak_invite_password_is_rejected(client, academy):
    member = Membership.objects.all_tenants().get(academy=academy)
    path = build_invite_url(member).removeprefix("http://testserver")
    client.post(path, {"new_password1": "12345678", "new_password2": "12345678"})
    member.refresh_from_db()
    assert member.status == "invited"


def test_invite_never_changes_an_existing_password(client, make_academy):
    User.objects.create_user("anita1@example.com", PASSWORD, full_name="Anita")
    member = Membership.objects.all_tenants().get(academy=make_academy())
    path = build_invite_url(member).removeprefix("http://testserver")
    client.post(path, {"new_password1": "Other-pass-123", "new_password2": "Other-pass-123"})
    assert User.objects.get(email="anita1@example.com").check_password(PASSWORD)


def test_tampered_and_expired_invites_fail(client, academy, settings):
    member = Membership.objects.all_tenants().get(academy=academy)
    path = build_invite_url(member).removeprefix("http://testserver")
    assert client.get(path[:-3] + "xx/").status_code == 410
    settings.INVITE_MAX_AGE = timedelta(seconds=-1)
    assert client.get(path).status_code == 410


def test_one_person_can_own_two_academies(make_academy):
    a = make_academy(1, admin_email="same@example.com")
    b = make_academy(2, admin_email="SAME@example.com")
    assert a.owner_id == b.owner_id


# --- tenancy: mandatory for each tenant model ---
@pytest.mark.parametrize("model", [Role, Membership, UsageCounter])
def test_tenant_isolation(make_academy, model):
    a, b = make_academy(1), make_academy(2)
    for academy in (a, b):
        UsageCounter.objects.create(academy=academy, period="2026-01")
    with tenant_context(a.pk):
        theirs = model.objects.all_tenants().filter(academy=b).first()
        assert set(model.objects.values_list("academy_id", flat=True)) == {a.pk}
        assert not model.objects.filter(pk=theirs.pk).exists()
        assert model.objects.filter(pk=theirs.pk).update(updated_at=timezone.now()) == 0
        assert model.objects.filter(pk=theirs.pk).delete()[0] == 0
    assert not model.objects.exists()  # no academy set -> nothing


def test_plan_limit_is_enforced(academy):
    PlatformPlan.objects.filter(code="growth").update(max_trainers=1)
    check_limit(academy, "trainers")
    role = Role.objects.all_tenants().get(academy=academy, base_type="trainer")
    user = User.objects.create_user("ravi@example.com", full_name="Ravi")
    Membership.objects.create(academy=academy, user=user, role=role)
    with pytest.raises(LimitExceeded):
        check_limit(academy, "trainers")
