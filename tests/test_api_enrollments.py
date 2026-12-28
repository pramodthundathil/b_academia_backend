from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from enrollments import services
from enrollments.models import Enrollment, EnrollmentLog, Payment


def post(api, url, body=None):
    return api.post(f"/api/v1/{url}/", body or {}, format="json")


@pytest.fixture
def student(academy, make_member):
    return make_member(academy, "student")


@pytest.fixture
def paid_course(academy, make_course):
    return make_course(academy, "Piano", name="Monthly", type="monthly", price=Decimal("1500"))


def body_for(student, course, tenant, **extra):
    with tenant(course.academy):
        plan = course.plans.get()
    return {
        "student": str(student.public_id),
        "course": str(course.public_id),
        "plan": str(plan.public_id),
        **extra,
    }


@pytest.fixture
def enrolled(api, student, paid_course, tenant):
    body = body_for(student, paid_course, tenant, method="upi", reference="UPI-1")
    r = post(api, "enrollments", body)
    assert r.status_code == 201, r.json()
    return r.json()["id"]


def get(pk, tenant, academy):
    with tenant(academy):
        return Enrollment.objects.get(public_id=pk)


def test_paid_enrolment_records_the_plan_price(api, enrolled):
    data = api.get(f"/api/v1/enrollments/{enrolled}/").json()
    assert data["has_access"] and data["recurring"]
    assert data["payments"][0]["amount"] == "1500.00"
    assert [x["action"] for x in data["logs"]] == ["enrolled"]
    assert api.get("/api/v1/payments/").json()["results"][0]["reference"] == "UPI-1"
    dashboard = api.get("/api/v1/dashboard/").json()
    assert Decimal(dashboard["revenue_30_days"]) == 1500


def test_payment_details_are_required(api, student, paid_course, tenant):
    r = post(api, "enrollments", body_for(student, paid_course, tenant))
    assert r.status_code == 409
    assert api.get("/api/v1/enrollments/").json()["count"] == 0


def test_no_double_enrolment(api, enrolled, student, paid_course, tenant):
    body = body_for(student, paid_course, tenant, method="cash", reference="2")
    assert post(api, "enrollments", body).status_code == 409
    assert api.get("/api/v1/payments/").json()["count"] == 1


def test_draft_course_and_suspended_student_are_refused(api, academy, student, make_course, tenant):
    draft = make_course(academy, "Draft", status="draft")
    assert post(api, "enrollments", body_for(student, draft, tenant)).status_code == 409
    live = make_course(academy, "Live")
    student.status = "suspended"
    student.save()
    assert post(api, "enrollments", body_for(student, live, tenant)).status_code == 409


def test_freeze_gives_the_time_back(api, enrolled, tenant, academy):
    url = f"enrollments/{enrolled}"
    before = get(enrolled, tenant, academy).access_expires_at
    assert post(api, f"{url}/freeze").status_code == 400  # a reason is needed
    r = post(api, f"{url}/freeze", {"reason": "Surgery"})
    assert r.json()["status"] == "frozen" and not r.json()["has_access"]
    with tenant(academy):
        Enrollment.objects.update(frozen_at=timezone.now() - timedelta(days=10))
    assert post(api, f"{url}/unfreeze", {"reason": "Back"}).json()["status"] == "active"
    gained = get(enrolled, tenant, academy).access_expires_at - before
    assert gained.days == 10


def test_extend_revoke_and_renew(api, enrolled, tenant, academy):
    url = f"enrollments/{enrolled}"
    old = get(enrolled, tenant, academy)
    post(api, f"{url}/extend", {"days": 30, "reason": "Gift"})
    now = get(enrolled, tenant, academy)
    assert (now.access_expires_at - old.access_expires_at).days == 30
    r = post(api, f"{url}/renew", {"method": "cash", "reference": "R2"})
    assert r.status_code == 200
    now = get(enrolled, tenant, academy)
    assert now.subscription_valid_until > old.subscription_valid_until
    assert post(api, f"{url}/revoke", {"reason": "Refund"}).json()["has_access"] is False
    assert post(api, f"{url}/revoke", {"reason": "Again"}).status_code == 409
    assert post(api, f"{url}/extend", {"days": 1, "reason": "x"}).status_code == 409


def test_access_rule(enrolled, tenant, academy):
    e = get(enrolled, tenant, academy)
    with tenant(academy):
        assert e.has_access
        e.subscription_valid_until = timezone.now() - timedelta(days=2)
        assert not e.has_access
        e.plan.grace_days = 3
        assert e.has_access


def test_daily_expiry(enrolled, tenant, academy):
    with tenant(academy):
        Enrollment.objects.update(access_expires_at=timezone.now() - timedelta(hours=1))
    assert services.expire_enrollments() == 1
    assert services.expire_enrollments() == 0
    assert get(enrolled, tenant, academy).status == "expired"


def test_expired_enrolment_can_be_renewed_unless_replaced(api, enrolled, tenant, academy):
    with tenant(academy):
        Enrollment.objects.update(status="expired")
    body = {"method": "cash", "reference": "R3"}
    assert post(api, f"enrollments/{enrolled}/renew", body).json()["status"] == "active"


def test_staff_cannot_revoke(api_for, academy, enrolled):
    staff = api_for(academy, "staff")
    assert post(staff, f"enrollments/{enrolled}/revoke", {"reason": "x"}).status_code == 403


def test_other_academy_sees_nothing(make_academy, api_for, enrolled, student, paid_course, tenant):
    two = make_academy(2)
    api = api_for(two)
    for url in ["enrollments", "payments"]:
        assert api.get(f"/api/v1/{url}/").json()["count"] == 0
    assert api.get(f"/api/v1/enrollments/{enrolled}/").status_code == 404
    assert post(api, f"enrollments/{enrolled}/revoke", {"reason": "x"}).status_code == 404
    body = body_for(student, paid_course, tenant)
    assert post(api, "enrollments", body).status_code == 400
    with tenant(two):
        assert not EnrollmentLog.objects.exists() and not Payment.objects.exists()


def test_course_with_students_can_be_deleted_and_preserves_enrollment(api, enrolled, paid_course):
    assert api.delete(f"/api/v1/courses/{paid_course.public_id}/").status_code == 204
    res = api.get(f"/api/v1/enrollments/{enrolled}/")
    assert res.status_code == 200
    assert res.data["course"] == "Piano"
    assert res.data["course_id"] is None
    assert res.data["course_deleted"] is True


def test_bad_filter_values_do_not_crash(api):
    for url in ["enrollments/?student=abc", "student-plans/?active=maybe", "courses/?page=x"]:
        assert api.get(f"/api/v1/{url}").status_code in (400, 404)


# --- academy data --------------------------------------------------------------
def test_academy_settings(api, academy):
    data = api.get("/api/v1/academy/").json()
    assert len(data["states"]) > 30
    r = api.patch("/api/v1/academy/", {"name": "New name", "slug": "hack"}, format="json")
    assert r.json()["name"] == "New name" and r.json()["slug"] == "bright-1"
    r = api.patch("/api/v1/academy/", {"gstin": "29ABCDE1234F1Z5"}, format="json")
    assert "gstin" in r.json()["error"]["details"]
    r = api.patch("/api/v1/academy/branding/", {"primary_color": "#112233"}, format="json")
    assert r.json()["primary_color"] == "#112233"
    r = api.patch("/api/v1/academy/branding/", {"primary_color": "red;}"}, format="json")
    assert r.status_code == 400


def test_subscription_and_invoices(api, academy, admin, make_academy):
    from tenants.services import issue_invoice

    sub = api.get("/api/v1/academy/subscription/").json()
    assert sub["status"] == "trial" and sub["usage"]
    issue_invoice(academy, actor=admin)
    issue_invoice(make_academy(2), actor=admin)
    assert api.get("/api/v1/academy/invoices/").json()["count"] == 1


def test_schema_builds(db, tmp_path):
    from django.core.management import call_command

    call_command("spectacular", file=str(tmp_path / "schema.yml"))


# --- what a student sees of their own payments
MINE = "/api/v1/learn/payments/"


def test_student_sees_only_their_own_payments(api_for, academy, enrolled, student, make_academy):
    mine = api_for(academy, student).get(MINE).json()
    assert mine["count"] == 1
    assert set(mine["results"][0]) == {
        "id", "course", "amount", "currency", "method_label", "reference", "paid_at",
    }  # fmt: skip
    assert api_for(academy, "student").get(MINE).json()["count"] == 0
    other = make_academy(2, admin_email="other@example.com")
    assert api_for(other, "student").get(MINE).json()["count"] == 0


def test_my_payments_need_sign_in(client, db):
    assert client.get(MINE).status_code == 401


def test_my_payments_queries_do_not_grow(api_for, academy, enrolled, student, tenant):
    client = api_for(academy, student)

    def measure():
        with CaptureQueriesContext(connection) as queries:
            assert client.get(MINE).status_code == 200
        return len(queries)

    measure()
    before = measure()
    with tenant(academy):
        e = Enrollment.objects.get()
        for n in range(5):
            Payment.objects.create(
                academy=academy, enrollment=e, amount=10, currency="INR", method="cash",
                reference=f"R{n}",
            )  # fmt: skip
    assert measure() == before
