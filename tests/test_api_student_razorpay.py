import hashlib
import hmac
import json
from decimal import Decimal
from unittest.mock import patch

import pytest

from assignments.models import Assignment
from common.models import AuditLog
from courses import services as courses
from courses.models import Lesson, Material, Topic
from enrollments.models import Enrollment, Payment, StudentPlan, SubjectAccess
from exams.models import Exam, Question
from tenants import razorpay

WEBHOOK = "/api/v1/webhooks/razorpay/"


def sign(message: str, secret: str) -> str:
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


class FakeAcademyRazorpay:
    """Stands in for `tenants.razorpay._request` and tracks the key/secret used."""

    def __init__(self):
        self.orders = 0
        self.items = []
        self.calls = []
        self.error = None
        self.amount = 0

    def __call__(self, path, body, key_id, key_secret):
        self.calls.append((path, key_id, key_secret))
        if path == "/orders":
            self.orders += 1
            self.amount = body["amount"]
            return {"id": f"acad_order_{self.orders}"}
        if self.error:
            raise razorpay.GatewayError(self.error)
        if path.endswith("/capture"):
            return {**self.items[-1], "status": "captured"}
        return {"items": self.items}

    def pay(self, id="pay_s1", order_id=None, status="captured", **extra):
        payment = {
            "id": id,
            "order_id": order_id or f"acad_order_{self.orders}",
            "status": status,
            "amount": self.amount,
            "currency": "INR",
            **extra,
        }
        self.items.append(payment)
        return payment


@pytest.fixture
def gateway():
    fake = FakeAcademyRazorpay()
    with patch("tenants.razorpay._request", fake):
        yield fake


@pytest.fixture
def configured_academy(api, academy):
    r = api.patch(
        "/api/v1/academy/",
        {
            "razorpay_key_id": "rzp_acad_key",
            "razorpay_key_secret": "rzp_acad_secret",
            "razorpay_webhook_secret": "rzp_acad_hook",
        },
        format="json",
    )
    assert r.status_code == 200
    academy.refresh_from_db()
    return academy


@pytest.fixture
def two_subjects(configured_academy, make_course, tenant):
    course = make_course(
        configured_academy, "Music Theory", name="Full", type="one_time", price=3000
    )
    with tenant(configured_academy):
        s1 = courses.add_item(courses.Subject, course, title="Harmony")
        l1 = courses.add_item(Lesson, s1, title="H1")
        t1 = courses.add_item(Topic, l1, title="H1 Topic")
        m1 = Material.objects.create(
            academy=configured_academy,
            course=course,
            topic=t1,
            kind="link",
            title="Harmony Link",
            url="https://example.com/h1",
            ready=True,
            is_required=True,
        )
        a1 = Assignment.objects.create(
            academy=configured_academy, subject=s1, title="Harmony HW", is_published=True
        )
        e1 = Exam.objects.create(
            academy=configured_academy, course=course, title="Harmony Exam", is_published=True
        )
        e1.lessons.add(l1)
        Question.objects.create(
            academy=configured_academy,
            exam=e1,
            kind="single",
            prompt="Q1",
            options=["A", "B"],
            correct=[0],
            marks=5,
        )

        s2 = courses.add_item(courses.Subject, course, title="Rhythm")
        l2 = courses.add_item(Lesson, s2, title="R1")
        t2 = courses.add_item(Topic, l2, title="R1 Topic")
        m2 = Material.objects.create(
            academy=configured_academy,
            course=course,
            topic=t2,
            kind="link",
            title="Rhythm Link",
            url="https://example.com/r1",
            ready=True,
            is_required=True,
        )
        a2 = Assignment.objects.create(
            academy=configured_academy, subject=s2, title="Rhythm HW", is_published=True
        )
        e2 = Exam.objects.create(
            academy=configured_academy, course=course, title="Rhythm Exam", is_published=True
        )
        e2.lessons.add(l2)
        Question.objects.create(
            academy=configured_academy,
            exam=e2,
            kind="single",
            prompt="Q2",
            options=["A", "B"],
            correct=[0],
            marks=5,
        )

        p1 = StudentPlan.objects.create(
            academy=configured_academy,
            course=course,
            subject=s1,
            name="Harmony Plan",
            type="one_time",
            price=Decimal("1200"),
        )
        p2 = StudentPlan.objects.create(
            academy=configured_academy,
            course=course,
            subject=s2,
            name="Rhythm Plan",
            type="one_time",
            price=Decimal("1500"),
        )
    return {
        "course": course,
        "s1": s1,
        "t1": t1,
        "m1": m1,
        "a1": a1,
        "e1": e1,
        "p1": p1,
        "s2": s2,
        "t2": t2,
        "m2": m2,
        "a2": a2,
        "e2": e2,
        "p2": p2,
    }


def test_academy_razorpay_keys_are_saved_without_leaking_secrets(api, academy):
    assert not api.get("/api/v1/academy/").json()["razorpay_configured"]
    r = api.patch(
        "/api/v1/academy/",
        {
            "razorpay_key_id": "rzp_live_123",
            "razorpay_key_secret": "super_secret_xyz",
            "razorpay_webhook_secret": "hook_secret_xyz",
        },
        format="json",
    )
    assert r.status_code == 200
    body = r.json()
    assert body["razorpay_key_id"] == "rzp_live_123"
    assert body["razorpay_configured"] is True
    assert "super_secret_xyz" not in str(body)
    assert "hook_secret_xyz" not in str(body)
    me = api.get("/api/v1/me/").json()["academy"]
    assert me["razorpay_configured"] is True
    assert "super_secret_xyz" not in str(me)
    log = AuditLog.objects.filter(action="academy.updated").first()
    assert "super_secret_xyz" not in str(log.after)
    assert "hook_secret_xyz" not in str(log.after)


def test_razorpay_mode_requires_academy_keys(api, academy, make_member, make_course, tenant):
    student = make_member(academy, "student")
    course = make_course(academy, "Guitar", name="Paid", type="one_time", price=500)
    with tenant(academy):
        plan = course.plans.get()
    r = api.post(
        "/api/v1/enrollments/",
        {
            "student": str(student.public_id),
            "course": str(course.public_id),
            "plan": str(plan.public_id),
            "payment_mode": "razorpay",
        },
        format="json",
    )
    assert r.status_code == 409
    assert "Razorpay keys" in r.json()["error"]["message"]


def test_subject_plan_validation_and_filtering(api, configured_academy, two_subjects, make_course):
    other = make_course(configured_academy, "Other")
    r = api.post(
        "/api/v1/student-plans/",
        {
            "course": str(other.public_id),
            "subject": str(two_subjects["s1"].public_id),
            "name": "Bad",
            "type": "one_time",
            "price": "100",
        },
        format="json",
    )
    assert r.status_code == 400
    filtered = api.get(f"/api/v1/student-plans/?subject={two_subjects['s1'].public_id}").json()
    assert filtered["count"] == 1
    assert filtered["results"][0]["subject_title"] == "Harmony"


def test_subject_razorpay_locks_until_paid_and_unlocks_only_paid_subject(
    api, api_for, configured_academy, make_member, two_subjects, gateway, tenant
):
    student = make_member(configured_academy, "student")
    student_api = api_for(configured_academy, student)
    course = two_subjects["course"]
    s1, p1 = two_subjects["s1"], two_subjects["p1"]
    s2, p2 = two_subjects["s2"], two_subjects["p2"]

    # 1. Academy adds student to Subject 1 with Razorpay payment pending.
    r = api.post(
        "/api/v1/enrollments/",
        {
            "student": str(student.public_id),
            "course": str(course.public_id),
            "plan": str(p1.public_id),
            "subject": str(s1.public_id),
            "payment_mode": "razorpay",
        },
        format="json",
    )
    assert r.status_code == 201, r.json()
    enr = r.json()
    assert enr["has_access"] is False
    assert enr["payment_status"] == "pending"
    assert enr["access_scope"] == "subjects"
    sa1_id = enr["subject_accesses"][0]["id"]
    assert enr["subject_accesses"][0]["has_access"] is False

    # Student sees pending course & subject in learn/courses, but cannot open content.
    my_courses = student_api.get("/api/v1/learn/courses/").json()["results"]
    assert len(my_courses) == 1 and my_courses[0]["has_access"] is False
    assert student_api.get(f"/api/v1/learn/courses/{course.public_id}/").status_code == 403
    assert (
        student_api.get(
            f"/api/v1/learn/courses/{course.public_id}/topics/{two_subjects['t1'].public_id}/"
        ).status_code
        == 403
    )
    assert (
        student_api.post(
            f"/api/v1/learn/materials/{two_subjects['m1'].public_id}/opened/"
        ).status_code
        == 403
    )
    assert (
        student_api.get(f"/api/v1/learn/assignments/{two_subjects['a1'].public_id}/").status_code
        == 403
    )
    assert (
        student_api.post(f"/api/v1/learn/exams/{two_subjects['e1'].public_id}/start/").status_code
        == 403
    )

    # 2. Student initiates Razorpay checkout using the academy's own Razorpay keys.
    pay_res = student_api.post(f"/api/v1/learn/subject-access/{sa1_id}/pay/")
    assert pay_res.status_code == 200, pay_res.json()
    checkout = pay_res.json()
    assert checkout["paid"] is False
    assert checkout["key"] == "rzp_acad_key"
    assert checkout["amount"] == 120000
    assert checkout["order_id"] == "acad_order_1"
    assert gateway.calls[-1] == ("/orders", "rzp_acad_key", "rzp_acad_secret")

    # Forged signature is rejected; failed payment is rejected.
    assert (
        student_api.post(
            f"/api/v1/learn/subject-access/{sa1_id}/confirm/",
            {"payment_id": "pay_s1", "signature": "wrong"},
            format="json",
        ).status_code
        == 409
    )
    gateway.pay(status="failed")
    assert (
        student_api.post(
            f"/api/v1/learn/subject-access/{sa1_id}/confirm/",
            {"payment_id": "pay_s1", "signature": sign("acad_order_1|pay_s1", "rzp_acad_secret")},
            format="json",
        ).status_code
        == 409
    )

    # 3. Captured payment unlocks Subject 1.
    gateway.items.clear()
    gateway.pay(id="pay_s1", status="captured")
    confirm_res = student_api.post(
        f"/api/v1/learn/subject-access/{sa1_id}/confirm/",
        {"payment_id": "pay_s1", "signature": sign("acad_order_1|pay_s1", "rzp_acad_secret")},
        format="json",
    )
    assert confirm_res.status_code == 200
    assert confirm_res.json() == {"paid": True}

    # Confirming again is idempotent.
    assert (
        student_api.post(
            f"/api/v1/learn/subject-access/{sa1_id}/confirm/",
            {"payment_id": "pay_s1", "signature": sign("acad_order_1|pay_s1", "rzp_acad_secret")},
            format="json",
        ).status_code
        == 200
    )
    with tenant(configured_academy):
        assert Payment.objects.count() == 1
        p = Payment.objects.get()
        assert p.method == "razorpay" and p.amount == Decimal("1200.00")

    # Subject 1 is now open!
    tree = student_api.get(f"/api/v1/learn/courses/{course.public_id}/").json()
    assert len(tree["subjects"]) == 1 and tree["subjects"][0]["has_access"] is True
    assert (
        student_api.get(
            f"/api/v1/learn/courses/{course.public_id}/topics/{two_subjects['t1'].public_id}/"
        ).status_code
        == 200
    )
    assert (
        student_api.post(
            f"/api/v1/learn/materials/{two_subjects['m1'].public_id}/opened/"
        ).status_code
        == 200
    )
    assert (
        student_api.get(f"/api/v1/learn/assignments/{two_subjects['a1'].public_id}/").status_code
        == 200
    )
    assert (
        student_api.post(f"/api/v1/learn/exams/{two_subjects['e1'].public_id}/start/").status_code
        == 200
    )

    # Subject 2 is NOT accessible!
    assert (
        student_api.get(
            f"/api/v1/learn/courses/{course.public_id}/topics/{two_subjects['t2'].public_id}/"
        ).status_code
        == 403
    )
    assert (
        student_api.get(f"/api/v1/learn/assignments/{two_subjects['a2'].public_id}/").status_code
        == 403
    )
    assert (
        student_api.post(f"/api/v1/learn/exams/{two_subjects['e2'].public_id}/start/").status_code
        == 403
    )

    # 4. Academy adds Subject 2 as pending Razorpay; Subject 1 stays open, Subject 2 is locked.
    r2 = api.post(
        "/api/v1/enrollments/",
        {
            "student": str(student.public_id),
            "course": str(course.public_id),
            "plan": str(p2.public_id),
            "subject": str(s2.public_id),
            "payment_mode": "razorpay",
        },
        format="json",
    )
    assert r2.status_code == 201
    assert r2.json()["payment_status"] == "partial"
    assert r2.json()["has_access"] is True
    tree2 = student_api.get(f"/api/v1/learn/courses/{course.public_id}/").json()
    assert [s["has_access"] for s in tree2["subjects"]] == [True, False]
    assert tree2["subjects"][1]["lessons"] == []

    # 5. Student starts pay for Subject 2 via enrollment endpoint, settled via academy webhook.
    pay2 = student_api.post(f"/api/v1/learn/enrollments/{enr['id']}/pay/", {}, format="json")
    assert pay2.status_code == 200
    assert pay2.json()["order_id"] == "acad_order_2" and pay2.json()["amount"] == 150000

    gateway.items.clear()
    payment_entity = gateway.pay(id="pay_s2", order_id="acad_order_2", status="captured")
    hook_body = json.dumps(
        {"event": "payment.captured", "payload": {"payment": {"entity": payment_entity}}}
    )
    hook_res = student_api.post(
        f"{WEBHOOK}{configured_academy.public_id}/",
        hook_body,
        content_type="application/json",
        headers={"X-Razorpay-Signature": sign(hook_body, "rzp_acad_hook")},
    )
    assert hook_res.status_code == 200

    # Both subjects are now unlocked!
    assert (
        student_api.get(
            f"/api/v1/learn/courses/{course.public_id}/topics/{two_subjects['t2'].public_id}/"
        ).status_code
        == 200
    )
    with tenant(configured_academy):
        assert Enrollment.objects.get().payment_status == "paid"
        assert Payment.objects.count() == 2


def test_academy_grant_without_payment_and_manual_payment_options(
    api, api_for, configured_academy, make_member, two_subjects, tenant
):
    s_free = make_member(configured_academy, "student")
    s_manual = make_member(configured_academy, "student")
    course = two_subjects["course"]
    s1, p1 = two_subjects["s1"], two_subjects["p1"]
    s2, p2 = two_subjects["s2"], two_subjects["p2"]

    # 1. Grant access without payment directly at enrollment time.
    r1 = api.post(
        "/api/v1/enrollments/",
        {
            "student": str(s_free.public_id),
            "course": str(course.public_id),
            "plan": str(p1.public_id),
            "subject": str(s1.public_id),
            "payment_mode": "without_payment",
            "reason": "Full scholarship",
        },
        format="json",
    )
    assert r1.status_code == 201, r1.json()
    assert r1.json()["has_access"] is True
    assert r1.json()["payment_status"] == "waived"
    with tenant(configured_academy):
        assert Payment.objects.count() == 0

    free_client = api_for(configured_academy, s_free)
    assert (
        free_client.get(
            f"/api/v1/learn/courses/{course.public_id}/topics/{two_subjects['t1'].public_id}/"
        ).status_code
        == 200
    )

    # 2. Add Subject 2 as pending Razorpay, then academy grants access without payment later.
    r2 = api.post(
        "/api/v1/enrollments/",
        {
            "student": str(s_free.public_id),
            "course": str(course.public_id),
            "plan": str(p2.public_id),
            "subject": str(s2.public_id),
            "payment_mode": "razorpay",
        },
        format="json",
    )
    assert r2.status_code == 201
    assert (
        free_client.get(
            f"/api/v1/learn/courses/{course.public_id}/topics/{two_subjects['t2'].public_id}/"
        ).status_code
        == 403
    )
    grant = api.post(
        f"/api/v1/enrollments/{r1.json()['id']}/grant-access/",
        {"reason": "Fee waived"},
        format="json",
    )
    assert grant.status_code == 200
    assert grant.json()["payment_status"] == "waived"
    assert (
        free_client.get(
            f"/api/v1/learn/courses/{course.public_id}/topics/{two_subjects['t2'].public_id}/"
        ).status_code
        == 200
    )

    # 3. Enrol another student as pending Razorpay, then academy marks paid by manual!
    r3 = api.post(
        "/api/v1/enrollments/",
        {
            "student": str(s_manual.public_id),
            "course": str(course.public_id),
            "plan": str(p1.public_id),
            "subject": str(s1.public_id),
            "payment_mode": "razorpay",
        },
        format="json",
    )
    assert r3.status_code == 201
    assert r3.json()["has_access"] is False
    rec = api.post(
        f"/api/v1/enrollments/{r3.json()['id']}/record-payment/",
        {"method": "cash", "reference": "CASH-99", "reason": "Paid at desk"},
        format="json",
    )
    assert rec.status_code == 200
    assert rec.json()["has_access"] is True
    assert rec.json()["payment_status"] == "paid"
    manual_client = api_for(configured_academy, s_manual)
    assert (
        manual_client.get(
            f"/api/v1/learn/courses/{course.public_id}/topics/{two_subjects['t1'].public_id}/"
        ).status_code
        == 200
    )
    with tenant(configured_academy):
        p = Payment.objects.get()
        assert p.method == "cash" and p.reference == "CASH-99" and p.amount == Decimal("1200.00")


def test_course_level_razorpay_and_student_isolation(
    api, api_for, configured_academy, make_member, two_subjects, gateway
):
    s1 = make_member(configured_academy, "student")
    s2 = make_member(configured_academy, "student")
    c1, c2 = api_for(configured_academy, s1), api_for(configured_academy, s2)
    course = two_subjects["course"]
    full_plan = course.plans.model._base_manager.get(course=course, subject__isnull=True)

    r = api.post(
        "/api/v1/enrollments/",
        {
            "student": str(s1.public_id),
            "course": str(course.public_id),
            "plan": str(full_plan.public_id),
            "payment_mode": "razorpay",
        },
        format="json",
    )
    assert r.status_code == 201
    eid = r.json()["id"]
    assert c1.get(f"/api/v1/learn/courses/{course.public_id}/").status_code == 403

    # Another student cannot pay for s1's enrolment.
    assert c2.post(f"/api/v1/learn/enrollments/{eid}/pay/", {}, format="json").status_code == 404

    pay = c1.post(f"/api/v1/learn/enrollments/{eid}/pay/", {}, format="json")
    assert pay.status_code == 200 and pay.json()["amount"] == 300000
    gateway.pay(id="pay_full", status="captured")
    assert (
        c1.post(
            f"/api/v1/learn/enrollments/{eid}/confirm/",
            {
                "payment_id": "pay_full",
                "signature": sign("acad_order_1|pay_full", "rzp_acad_secret"),
            },
            format="json",
        ).status_code
        == 200
    )
    assert c1.get(f"/api/v1/learn/courses/{course.public_id}/").status_code == 200
    assert SubjectAccess.objects.all_tenants().count() == 0
