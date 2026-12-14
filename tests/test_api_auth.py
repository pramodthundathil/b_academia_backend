import re

import pytest
from django.core import mail
from rest_framework.test import APIClient

from home_auth.models import LoginHistory, User
from tests.conftest import PASSWORD

LOGIN = "/api/v1/auth/login/"
REFRESH = "/api/v1/auth/refresh/"


@pytest.fixture
def admin_member(academy, make_member):
    return make_member(academy, "academy_admin", email="head@example.com")


def login(client, email="head@example.com", password=PASSWORD):
    return client.post(LOGIN, {"email": email, "password": password}, format="json")


def bearer(client, response):
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.json()['access']}")


def test_login_gives_token_cookie_and_profile(admin_member):
    c = APIClient()
    r = login(c)
    assert r.status_code == 200
    cookie = r.cookies["refresh"]
    assert cookie["httponly"] and cookie["samesite"] == "Strict"
    assert cookie["path"] == "/api/v1/auth/"
    assert "refresh" not in r.json()
    bearer(c, r)
    me = c.get("/api/v1/me/").json()
    assert me["academy"]["name"] == "Bright Minds 1"
    assert "student.create" in me["permissions"]
    assert LoginHistory.objects.filter(user=admin_member.user).exists()


def test_wrong_password_and_lockout(admin_member):
    c = APIClient()
    r = login(c, password="nope")
    assert r.status_code == 401
    assert r.json()["error"]["message"] == "That email and password do not match."
    for _ in range(10):
        r = login(c, password="nope")
    assert r.status_code == 429
    assert login(c).status_code == 429  # even the right password waits


@pytest.mark.parametrize("status", ["invited", "suspended"])
def test_inactive_members_cannot_sign_in(academy, make_member, status):
    make_member(academy, "staff", email="head@example.com", status=status)
    assert login(APIClient()).status_code == 403


def test_super_admin_is_not_an_academy_member(admin):
    assert login(APIClient(), "boss@example.com").status_code == 403


def test_refresh_rotates_and_old_token_dies(admin_member):
    c = APIClient()
    old = login(c).cookies["refresh"].value
    r = c.post(REFRESH)
    assert r.json()["access"]
    assert r.cookies["refresh"].value != old
    c.cookies["refresh"] = old
    assert c.post(REFRESH).status_code == 401


def test_refresh_without_cookie_is_signed_out_not_an_error(db):
    r = APIClient().post(REFRESH)
    assert (r.status_code, r.json()) == (200, {"access": None})


def test_logout_kills_refresh(admin_member):
    c = APIClient()
    raw = login(c).cookies["refresh"].value
    assert c.post("/api/v1/auth/logout/").status_code == 204
    c.cookies["refresh"] = raw
    assert c.post(REFRESH).status_code == 401


def test_suspending_a_member_ends_their_session_at_once(admin_member):
    c = APIClient()
    bearer(c, login(c))
    admin_member.status = "suspended"
    admin_member.save()
    assert c.get("/api/v1/me/").status_code == 401
    assert c.post(REFRESH).status_code == 401


def test_changing_password_signs_out_other_devices(admin_member):
    here, other = APIClient(), APIClient()
    bearer(here, login(here))
    bearer(other, login(other))
    r = here.post(
        "/api/v1/auth/password/change/",
        {"current": PASSWORD, "new": "An0ther-pass-11"},
        format="json",
    )
    assert r.status_code == 200
    assert other.get("/api/v1/me/").status_code == 401
    assert other.post(REFRESH).status_code == 401
    bearer(here, r)
    assert here.get("/api/v1/me/").status_code == 200
    assert here.post(REFRESH).status_code == 200


def test_choosing_between_two_academies(make_academy, make_member, tenant):
    one, two, other = make_academy(1), make_academy(2), make_academy(3)
    member = make_member(one, "staff", email="head@example.com")
    with tenant(two):
        from rbac.models import Membership, Role

        Membership.objects.create(
            academy=two,
            user=member.user,
            role=Role.objects.get(base_type="trainer"),
            status="active",
        )
    c = APIClient()
    body = login(c).json()
    assert body["requires_academy_selection"] and "access" not in body
    assert [a["name"] for a in body["academies"]] == ["Bright Minds 1", "Bright Minds 2"]

    def select(academy):
        return c.post(
            "/api/v1/auth/select-academy/",
            {"selection_token": body["selection_token"], "academy_id": str(academy.public_id)},
            format="json",
        )

    assert select(other).status_code == 404
    r = select(two)
    bearer(c, r)
    assert c.get("/api/v1/me/").json()["role"]["base_type"] == "trainer"
    r = c.post("/api/v1/auth/switch-academy/", {"academy_id": str(one.public_id)}, format="json")
    bearer(c, r)
    assert c.get("/api/v1/me/").json()["role"]["base_type"] == "staff"


def test_cancelled_academy_blocks_login(academy, admin_member):
    academy.status = "cancelled"
    academy.save()
    assert login(APIClient()).status_code == 403


def test_suspended_academy_can_read_but_not_change(academy, api):
    academy.status = "suspended"
    academy.save()
    assert api.get("/api/v1/students/").status_code == 200
    r = api.post("/api/v1/students/", {"full_name": "A", "email": "a@b.co"}, format="json")
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "academy_suspended"


def test_invite_is_accepted_in_the_react_app(academy):
    link = re.search(r"http://testserver(/invite/\S+)", mail.outbox[0].body).group(1)
    url = "/api/v1/auth" + link
    c = APIClient()
    info = c.get(url).json()
    assert info["needs_password"] and info["academy"] == "Bright Minds 1"
    weak = c.post(url, {"password": "123"}, format="json")
    assert weak.status_code == 400 and "password" in weak.json()["error"]["details"]
    assert c.post(url, {"password": PASSWORD}, format="json").status_code == 204
    assert login(c, "anita1@example.com").status_code == 200
    assert c.post(url, {"password": PASSWORD}, format="json").status_code == 409


def test_password_reset(admin_member, django_capture_on_commit_callbacks):
    c = APIClient()
    mail.outbox.clear()
    for email in ["nobody@example.com", "head@example.com"]:
        with django_capture_on_commit_callbacks(execute=True):
            r = c.post("/api/v1/auth/password/forgot/", {"email": email}, format="json")
        assert r.status_code == 204  # never says whether the account exists
    assert len(mail.outbox) == 1
    uid, token = re.search(r"/account/reset/([^/]+)/([^/]+)/", mail.outbox[0].body).groups()
    body = {"uid": uid, "token": token, "password": "An0ther-pass-11"}
    reset = "/api/v1/auth/password/reset/"
    assert c.post(reset, {**body, "uid": "%%"}, format="json").status_code == 409
    assert c.post(reset, body, format="json").status_code == 204
    assert c.post(reset, body, format="json").status_code == 409  # single use
    assert login(c, password="An0ther-pass-11").status_code == 200
    assert User.objects.get(email="head@example.com").check_password("An0ther-pass-11")


def test_tampered_token_is_refused(api):
    api.credentials(HTTP_AUTHORIZATION="Bearer not-a-token")
    assert api.get("/api/v1/me/").status_code == 401
