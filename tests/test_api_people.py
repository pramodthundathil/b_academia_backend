import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext

from rbac.models import Membership, Role
from rbac.selectors import role_permissions

NEW = {"full_name": "Ravi Kumar", "email": "Ravi@Example.com", "phone": "+919876500001"}


def post(api, url, body=None):
    return api.post(f"/api/v1/{url}/", body or {}, format="json")


def upload(api, text):
    file = SimpleUploadedFile("s.csv", text.encode(), content_type="text/csv")
    return api.post("/api/v1/students/import/", {"file": file})


def test_add_student_sends_invite(api, mailoutbox, django_capture_on_commit_callbacks):
    mailoutbox.clear()
    with django_capture_on_commit_callbacks(execute=True):
        r = post(api, "students", NEW)
    assert r.status_code == 201
    assert r.json()["email"] == "ravi@example.com" and r.json()["status"] == "invited"
    assert mailoutbox[0].to == ["ravi@example.com"]
    assert post(api, "students", NEW).json()["error"]["code"] == "conflict"


def test_plan_limit_is_enforced(api, academy):
    plan = academy.subscription.plan
    plan.max_students = 1
    plan.save()
    assert post(api, "students", NEW).status_code == 201
    r = post(api, "students", {"full_name": "B", "email": "b@example.com"})
    assert (r.status_code, r.json()["error"]["code"]) == (409, "limit_reached")


@pytest.mark.parametrize("who", ["staff", "trainer", "student"])
def test_only_allowed_roles_manage_staff(api_for, academy, who):
    client = api_for(academy, who)
    assert client.get("/api/v1/staff/").status_code == 403
    assert post(client, "staff", NEW).status_code == 403
    assert client.get("/api/v1/roles/").status_code == 403


def test_signed_out(client):
    for url in ["students", "courses", "enrollments", "payments", "me", "dashboard"]:
        assert client.get(f"/api/v1/{url}/").status_code == 401


def test_search_filter_and_paging(api, academy, make_member):
    for i in range(25):
        make_member(academy, "student", email=f"s{i:02}@x.co")
    page = api.get("/api/v1/students/").json()
    assert (page["count"], len(page["results"])) == (25, 20)
    assert len(api.get("/api/v1/students/?page=2").json()["results"]) == 5
    assert len(api.get("/api/v1/students/?page_size=1000").json()["results"]) == 25
    assert api.get("/api/v1/students/?search=s07@").json()["count"] == 1
    assert api.get("/api/v1/students/?status=invited").json()["count"] == 0
    assert api.get("/api/v1/students/?page=99").status_code == 404


def test_people_of_another_academy_are_invisible(make_academy, api_for, make_member):
    one, two = make_academy(1), make_academy(2)
    api = api_for(one)
    student = make_member(two, "student")
    assert api.get("/api/v1/students/").json()["count"] == 0
    url = f"/api/v1/students/{student.public_id}/"
    assert api.get(url).status_code == 404
    assert api.patch(url, {"full_name": "X"}, format="json").status_code == 404
    assert post(api, f"students/{student.public_id}/suspend").status_code == 404


def test_edit_only_people_of_this_academy_alone(make_academy, api_for, make_member, tenant):
    one, two = make_academy(1), make_academy(2)
    api, student = api_for(one), make_member(one, "student")
    url = f"/api/v1/students/{student.public_id}/"
    assert api.patch(url, {"full_name": "New"}, format="json").json()["full_name"] == "New"
    with tenant(two):
        role = Role.objects.get(base_type="student")
        Membership.objects.create(academy=two, user=student.user, role=role, status="active")
    assert api.patch(url, {"full_name": "Hijack"}, format="json").status_code == 409


def test_suspend_and_activate(api, academy, make_member):
    s = make_member(academy, "student")
    assert post(api, f"students/{s.public_id}/suspend").json()["status"] == "suspended"
    assert post(api, f"students/{s.public_id}/activate").json()["status"] == "active"


def test_cannot_suspend_or_demote_yourself(api):
    me = api.member
    assert post(api, f"staff/{me.public_id}/suspend").status_code == 409
    assert (
        post(api, f"staff/{me.public_id}/assign-role", {"role": str(me.role.public_id)}).status_code
        == 409
    )


def custom(academy, tenant, *codenames):
    from rbac.models import Permission

    with tenant(academy):
        role = Role.objects.create(academy=academy, name="Custom", base_type="custom")
    role.permissions.set(Permission.objects.filter(codename__in=codenames))
    return role


def test_nobody_can_grant_more_than_they_hold(academy, tenant, api_for, make_member):
    role = custom(
        academy, tenant, "role.view", "role.create", "role.update", "role.assign", "staff.view",
        "staff.create", "staff.suspend",
    )  # fmt: skip
    api = api_for(academy, make_member(academy, "custom", role=role))
    boss = make_member(academy, "academy_admin")
    staff = make_member(academy, "staff")
    with tenant(academy):
        admin_role = Role.objects.get(base_type="academy_admin")
        staff_role = Role.objects.get(base_type="staff", is_system=True)
    body = {"role": str(admin_role.public_id)}
    assert post(api, f"staff/{staff.public_id}/assign-role", body).status_code == 409
    assert post(api, "staff", {**NEW, **body}).status_code == 409
    assert post(api, f"staff/{boss.public_id}/suspend").status_code == 409
    escalate = {"name": "Sneaky", "permissions": ["academy.billing_manage"]}
    assert post(api, "roles", escalate).status_code == 409
    for target in (role, staff_role):
        r = api.patch(f"/api/v1/roles/{target.public_id}/", escalate, format="json")
        assert r.status_code == 409
    assert "academy.billing_manage" not in role_permissions(role)


def test_staff_cannot_invite_through_another_route(api, tenant, academy):
    """A student role cannot be used to add staff, and the reverse."""
    with tenant(academy):
        role = Role.objects.get(base_type="student")
    assert post(api, "staff", {**NEW, "role": str(role.public_id)}).status_code == 409


def test_role_changes_apply_at_once(api, academy, tenant, api_for, make_member):
    role = custom(academy, tenant, "student.view")
    other = api_for(academy, make_member(academy, "custom", role=role))
    assert other.get("/api/v1/students/").status_code == 200
    url = f"/api/v1/roles/{role.public_id}/"
    r = api.patch(url, {"name": "Custom", "permissions": ["course.view"]}, format="json")
    assert r.status_code == 200
    assert other.get("/api/v1/students/").status_code == 403
    assert other.get("/api/v1/courses/").status_code == 200
    assert api.delete(url).status_code == 409  # still in use


def test_roles(api, make_academy):
    roles = api.get("/api/v1/roles/").json()
    assert [r["name"] for r in roles["results"]] == [
        "Academy Admin", "Staff", "Trainer", "Student",
    ]  # fmt: skip
    fixed = roles["results"][3]["id"]
    body = {"name": "x", "permissions": []}
    assert api.patch(f"/api/v1/roles/{fixed}/", body, format="json").status_code == 409
    assert post(api, "roles", {"name": "R", "permissions": ["nope"]}).status_code == 400
    made = post(api, "roles", {"name": "R", "permissions": ["student.view"]})
    assert made.status_code == 201
    assert api.delete(f"/api/v1/roles/{made.json()['id']}/").status_code == 204
    other = make_academy(2)
    from common.context import tenant_context

    with tenant_context(other.pk):
        theirs = Role.objects.first()
    assert api.patch(f"/api/v1/roles/{theirs.public_id}/", body, format="json").status_code == 404
    assert api.get("/api/v1/permissions/").json()[0]["permissions"]


def test_csv_import(api):
    r = upload(api, "full_name,email,phone\nA One,a1@x.co,\nB Two,b2@x.co,\n,,\n")
    assert r.json() == {"created": 2}


def test_bad_csv_imports_nothing(api):
    r = upload(api, "full_name,email\nOk,ok@x.co\nBad,nope\nDup,ok@x.co\n")
    errors = r.json()["error"]["details"]["file"]
    assert r.status_code == 400 and "Row 3" in errors[0] and "twice" in errors[1]
    assert api.get("/api/v1/students/").json()["count"] == 0
    assert upload(api, "name\nx\n").status_code == 400
    assert upload(api, "").status_code == 400


def test_list_queries_do_not_grow(api, academy, make_member, make_course, tenant):
    from enrollments import services

    course = make_course(academy)

    def add(n):
        for _ in range(n):
            s = make_member(academy, "student")
            make_member(academy, "trainer")
            make_member(academy, "staff")
            make_course(academy, title=f"C{s.pk}")
            with tenant(academy):
                services.enroll(
                    academy, actor=s.user, student=s, course=course, plan=course.plans.first()
                )

    urls = ["students", "trainers", "staff", "courses", "enrollments", "roles", "payments"]
    urls = [f"/api/v1/{u}/?page_size=100" for u in urls] + ["/api/v1/dashboard/"]

    def measure():
        out = []
        for u in urls:
            with CaptureQueriesContext(
                connection,
            ) as ctx:
                assert api.get(u).status_code == 200
            out.append(len(ctx))
        return out

    add(2)
    measure()  # warm the permission cache
    few = measure()
    add(22)
    assert measure() == few
    assert max(few) <= 9
