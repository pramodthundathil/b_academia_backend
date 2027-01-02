from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.models import Sum
from django.test.utils import CaptureQueriesContext

from common.models import AuditLog
from hr.models import Attendance, Employee, EmployeeDocument, LeaveType
from ledger.models import JournalEntry, JournalLine
from notifications.models import Notification
from rbac.models import Membership, Permission, Role

BASE = "/api/v1"
NOW = datetime(2027, 1, 20, 12, tzinfo=ZoneInfo("Asia/Kolkata"))  # a Wednesday


@pytest.fixture(autouse=True)
def _today(monkeypatch):
    monkeypatch.setattr("hr.rules.timezone.now", lambda: NOW)


def post(api, url, body=None):
    return api.post(f"{BASE}/{url}/", body or {}, format="json")


def patch(api, url, body):
    return api.patch(f"{BASE}/{url}/", body, format="json")


def get(api, url, **params):
    return api.get(f"{BASE}/{url}/", params)


def ok(response, status=200):
    assert response.status_code == status, response.json()
    return response.json()


def refused(response, words=""):
    assert response.status_code == 409, response.content
    assert words in response.json()["error"]["message"]


def named(api, url, name):
    return next(r["id"] for r in ok(get(api, url))["results"] if r["name"] == name)


def add(api, name="Meera", salary=None, **extra):
    body = {"full_name": name, "joined_on": "2020-01-01", "type": "permanent", **extra}
    found = ok(post(api, "hr/employees", body), 201)
    if salary:
        pay(api, found["id"], salary)
    return found["id"]


def pay(api, employee, basic, starts_on="2026-10-01", **others):
    lines = [{"component": named(api, "hr/pay-components", "Basic"), "amount": basic}]
    for name, amount in others.items():
        full = {"hra": "House rent allowance (HRA)", "tds": "Income tax (TDS)"}[name]
        lines.append({"component": named(api, "hr/pay-components", full), "amount": amount})
    return ok(
        post(api, f"hr/employees/{employee}/salaries", {"starts_on": starts_on, "lines": lines}),
        201,
    )


def waiting(api, kind) -> dict:
    """The newest payment of a kind that waits in Accounts."""
    return ok(get(api, "accounts/payouts", kind=kind, show="waiting"))["results"][0]


def decide(api, item, how="approve", note=""):
    return post(api, f"my-hr/approvals/{item['approval']['id']}/{how}", {"note": note})


def send_money(api, item, **how):
    """Accounts pays something it approved."""
    how = {**PAID, **how}
    name = "Cash in hand" if how["method"] == "cash" else "Bank account"
    body = {**how, "ledger": named(api, "accounts/ledgers", name)}
    return post(api, f"accounts/payouts/{item['id']}/pay", body)


def through_accounts(api, kind, **how):
    item = waiting(api, kind)
    ok(decide(api, item))
    return ok(send_money(api, item, **how))


def start(api, month="2026-12-01"):
    return ok(post(api, "hr/payroll", {"month": month}), 201)


def slip_of(api, payroll, employee):
    [row] = ok(get(api, "hr/payslips", payroll=payroll, employee=employee))["results"]
    return ok(get(api, f"hr/payslips/{row['id']}"))


PAID = {"paid_on": "2027-01-05", "method": "bank", "reference": "NEFT1"}


@pytest.fixture
def make_hr(api_for, make_member, tenant):
    """Someone with only these permissions, who has an HR record."""

    def make(academy, *codes):
        with tenant(academy):
            role, _ = Role.objects.get_or_create(
                academy=academy, name=(" ".join(codes) or "none")[:80], base_type="custom"
            )
            role.permissions.set(Permission.objects.filter(codename__in=codes))
            member = make_member(academy, "custom", role=role)
            n = Employee.objects.count() + 100
            employee = Employee.objects.create(
                academy=academy, membership=member, full_name="-", code=f"T{n}",
                joined_on=date(2024, 1, 1),
            )  # fmt: skip
        client = api_for(academy, member)
        client.employee = str(employee.public_id)
        return client

    return make


@pytest.fixture
def media_files(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    return tmp_path


def attach(api, employee, name="pan.pdf", **extra):
    file = SimpleUploadedFile(name, b"%PDF-1.4 x")
    return api.post(
        f"{BASE}/hr/documents/", {"employee": employee, "kind": "pan", "file": file, **extra}
    )


# --- one academy never sees another ------------------------------------------------------
def test_academies_are_separate(api, api_for, make_academy, make_hr, academy, media_files, tenant):
    worker = make_hr(academy)
    e = worker.employee
    pay(api, e, 20000)
    document = ok(attach(api, e), 201)["id"]
    leave = ok(
        post(worker, "my-hr/leave", {
            "type": named(api, "hr/leave-types", "Casual leave"),
            "first": "2027-02-01", "last": "2027-02-01",
        }), 201,
    )["id"]  # fmt: skip
    claim = ok(
        post(worker, "my-hr/expenses", {
            "category": named(api, "hr/expense-categories", "Travel"),
            "spent_on": "2027-01-10", "amount": "100", "about": "Taxi",
        }), 201,
    )["id"]  # fmt: skip
    run = start(api)["id"]
    slip = slip_of(api, run, e)["id"]
    department = ok(post(api, "hr/departments", {"name": "Science"}), 201)["id"]
    holiday = ok(post(api, "hr/holidays", {"name": "Day", "day": "2027-01-26"}), 201)["id"]
    component = named(api, "hr/pay-components", "Basic")
    leave_type = named(api, "hr/leave-types", "Casual leave")
    category = named(api, "hr/expense-categories", "Travel")

    other_academy = make_academy(2)
    other = api_for(other_academy)
    lists = ("documents", "leave", "expenses", "payroll", "payslips", "departments", "holidays")
    for url in lists:
        assert ok(get(other, f"hr/{url}"))["count"] == 0, url
    seen = ok(get(other, "hr/employees"))["results"]
    assert [r["account"]["role"] for r in seen] == ["Academy Admin"]  # only their own owner
    for url in ("gratuity", "attendance", "pay-components", "leave-types", "expense-categories"):
        text = get(other, f"hr/{url}").content.decode()
        assert not any(x in text for x in (e, component, leave_type, category)), url

    for url in (
        f"employees/{e}", f"employees/{e}/private", f"employees/{e}/salaries",
        f"employees/{e}/leave-balances", f"employees/{e}/gratuity", f"payroll/{run}",
        f"payroll/{run}/register", f"payslips/{slip}",
    ):  # fmt: skip
        assert get(other, f"hr/{url}").status_code == 404, url
    theirs = {"component": named(other, "hr/pay-components", "Basic"), "amount": "1"}
    for url, body in {
        f"employees/{e}/access": {"role": named(other, "roles", "Staff"), "email": "a@b.co"},
        f"employees/{e}/exit": {"left_on": "2027-01-01", "exit_reason": "resigned"},
        f"employees/{e}/undo-exit": {},
        f"employees/{e}/salaries": {"starts_on": "2027-01-01", "lines": [theirs]},
        f"employees/{e}/leave-balances": {
            "type": named(other, "hr/leave-types", "Casual leave"), "days": 1, "note": "x",
        },
        f"employees/{e}/gratuity": {**PAID, "amount": "1"},
        f"leave/{leave}/approve": {}, f"leave/{leave}/decline": {"note": "x"},
        f"leave/{leave}/cancel": {},
        f"expenses/{claim}/approve": {}, f"expenses/{claim}/decline": {"note": "x"},
        f"expenses/{claim}/send": {},
        f"payroll/{run}/approve": {}, f"payroll/{run}/recalculate": {},
        f"payroll/{run}/reopen": {"note": "x"},
        f"payslips/{slip}/lines": {"kind": "earning", "name": "x", "amount": "1"},
        "attendance": {"day": "2027-01-19", "rows": [{"employee": e, "status": "absent"}]},
    }.items():  # fmt: skip
        assert post(other, f"hr/{url}", body).status_code == 404, url
    for url in (f"employees/{e}", f"employees/{e}/private"):
        assert patch(other, f"hr/{url}", {"address": "x", "job_title": "x"}).status_code == 404
    for url in (
        f"documents/{document}", f"payroll/{run}", f"departments/{department}",
        f"holidays/{holiday}", f"pay-components/{component}", f"leave-types/{leave_type}",
        f"expense-categories/{category}",
    ):  # fmt: skip
        assert other.delete(f"{BASE}/hr/{url}/").status_code == 404, url
        if url.split("/")[0] not in ("documents", "payroll"):
            assert patch(other, f"hr/{url}", {"name": "x"}).status_code == 404, url

    # Nor can anything of ours be used in theirs.
    mine = ok(get(other, "hr/employees"))["results"][0]["id"]
    line = {"component": component, "amount": "1"}
    body = {"starts_on": "2027-01-01", "lines": [line]}
    assert post(other, f"hr/employees/{mine}/salaries", body).status_code == 400
    for body in ({"department": department}, {"manager": e}):
        assert patch(other, f"hr/employees/{mine}", body).status_code == 400
    assert attach(other, e).status_code == 400
    with tenant(other_academy):
        assert JournalEntry.objects.count() == 0


# --- who may do what ---------------------------------------------------------------------
def test_students_trainers_and_staff_have_no_hr_panel(api_for, academy):
    for kind in ("student", "trainer", "staff"):
        client = api_for(academy, kind)
        for url in ("dashboard", "employees", "leave", "payroll", "payslips", "settings"):
            assert get(client, f"hr/{url}").status_code == 403, (kind, url)
    for url in ("my-hr", "my-hr/leave", "my-hr/payslips", "my-hr/leave-types"):
        assert get(api_for(academy, "student"), url).status_code == 404


def test_each_part_needs_its_own_permission(make_hr, academy, api):
    clerk = make_hr(academy, "staff.view")
    e = add(api, salary=30000)
    assert ok(get(clerk, f"hr/employees/{e}"))["name"] == "Meera"
    for url in ("private", "salaries", "gratuity", "leave-balances"):
        assert get(clerk, f"hr/employees/{e}/{url}").status_code == 403, url
    for url in ("documents", "payroll", "payslips", "expenses", "gratuity"):
        assert get(clerk, f"hr/{url}").status_code == 403, url
    assert set(ok(get(clerk, "hr/dashboard"))["numbers"]) == {
        "working", "joined", "contract_ending", "probation_ending", "to_approve",
    }  # fmt: skip
    assert patch(clerk, "hr/settings", {"pf_on": True}).status_code == 403
    assert (
        post(clerk, "hr/employees", {"full_name": "X", "joined_on": "2027-01-01"}).status_code
        == 403
    )


def test_nobody_decides_about_themselves_when_someone_else_can(api, make_hr, academy):
    hr = make_hr(
        academy, "staff.view", "salary.manage", "salary.view", "staff_leave.decide",
        "staff_leave.view", "hr.manage",
    )  # fmt: skip
    lines = [{"component": named(api, "hr/pay-components", "Basic"), "amount": "99999"}]
    body = {"starts_on": "2027-01-01", "lines": lines}
    refused(post(hr, f"hr/employees/{hr.employee}/salaries", body), "yourself")
    casual = named(api, "hr/leave-types", "Casual leave")
    days = {"type": casual, "first": "2027-02-01", "last": "2027-02-01"}
    asked = ok(post(hr, "my-hr/leave", days), 201)["id"]
    refused(post(hr, f"hr/leave/{asked}/approve"), "yourself")
    body = {"type": casual, "days": "5", "note": "x"}
    refused(post(hr, f"hr/employees/{hr.employee}/leave-balances", body), "yourself")
    assert ok(post(api, f"hr/leave/{asked}/approve"))["status"] == "approved"


# --- employees --------------------------------------------------------------------------
def test_everyone_who_works_here_is_an_employee(api, academy, tenant):
    [owner] = ok(get(api, "hr/employees"))["results"]
    assert owner["name"] == "Anita Rao" and owner["account"]["kind"] == "staff"
    ok(post(api, "trainers", {"full_name": "Tom", "email": "tom@example.com"}), 201)
    ok(post(api, "students", {"full_name": "Sam", "email": "sam@example.com"}), 201)
    names = [r["name"] for r in ok(get(api, "hr/employees"))["results"]]
    assert names == ["Anita Rao", "Tom"]
    with tenant(academy):
        assert Employee.objects.filter(membership__role__base_type="trainer").count() == 1


def test_add_with_and_without_a_sign_in(api, academy, tenant):
    driver = add(api, "Driver")
    assert ok(get(api, f"hr/employees/{driver}"))["account"] is None
    role = named(api, "roles", "Trainer")
    teacher = add(api, "Teacher", email="Teach@Example.com", role=role)
    found = ok(get(api, f"hr/employees/{teacher}"))
    assert found["account"]["kind"] == "trainer" and found["email"] == "teach@example.com"
    assert ok(get(api, "trainers"))["count"] == 1
    body = {"role": role, "email": "driver@example.com"}
    assert ok(post(api, f"hr/employees/{driver}/access", body))["account"]["status"] == "invited"
    refused(post(api, f"hr/employees/{driver}/access", body), "already")
    with tenant(academy):
        assert Employee.objects.count() == 3  # no second record was made
    student = named(api, "roles", "Student")
    body = {"full_name": "S", "joined_on": "2027-01-01", "email": "s@e.co", "role": student}
    refused(post(api, "hr/employees", body))


def test_a_trainer_role_needs_the_trainer_permission(api, make_hr, academy):
    hr = make_hr(academy, "staff.view", "staff.create")
    body = {"full_name": "T", "joined_on": "2027-01-01", "email": "t@e.co"}
    role = named(api, "roles", "Trainer")
    assert post(hr, "hr/employees", {**body, "role": role}).status_code == 403
    # Nor can HR give out more than it may do itself.
    refused(post(hr, "hr/employees", {**body, "role": named(api, "roles", "Academy Admin")}))


def test_employee_numbers_search_and_edit(api):
    one, two = add(api, "Asha"), add(api, "Binu", code="X9", job_title="Cook")
    assert ok(get(api, f"hr/employees/{one}"))["code"] == "EMP002"
    body = {"full_name": "C", "joined_on": "2027-01-01", "code": "X9"}
    refused(post(api, "hr/employees", body), "number")
    assert ok(get(api, "hr/employees", search="cook"))["count"] == 1
    assert ok(get(api, "hr/employees", search="asha"))["count"] == 1
    assert (
        ok(patch(api, f"hr/employees/{one}", {"full_name": "Asha K", "manager": two}))["manager"]
        == "Binu"
    )
    refused(patch(api, f"hr/employees/{two}", {"manager": one}), "own manager")
    refused(patch(api, f"hr/employees/{two}", {"code": "EMP002"}))


def test_private_details_are_checked_and_not_logged(api, make_hr, academy):
    e = add(api)
    url = f"hr/employees/{e}/private"
    for name, value in {
        "pan": "ABC", "uan": "12", "bank_ifsc": "X", "aadhaar_last4": "123456789012",
    }.items():  # fmt: skip
        assert patch(api, url, {name: value}).status_code == 400, name
    found = ok(patch(api, url, {"pan": "abcde1234f", "bank_account": "1234 5678 90"}))
    assert (found["pan"], found["bank_account"]) == ("ABCDE1234F", "1234567890")
    log = AuditLog.objects.get(action="employee.private_updated")
    assert log.after == {"changed": ["bank_account", "pan"]}


def test_documents(api, make_hr, academy, client, media_files, django_capture_on_commit_callbacks):
    worker, other = make_hr(academy), make_hr(academy)
    found = ok(attach(api, worker.employee, expires_on="2027-02-01"), 201)
    assert attach(api, worker.employee, "bad.exe").status_code == 409
    assert ok(get(api, "hr/documents/summary"))["expiring"] == 1
    assert ok(get(api, "hr/dashboard"))["numbers"]["documents_ending"] == 1
    assert client.get(found["link"]).status_code == 200
    [own] = ok(get(worker, "my-hr/documents"))["results"]
    assert client.get(own["link"]).status_code == 200
    assert ok(get(other, "my-hr/documents"))["count"] == 0
    # Being signed in is not enough: a link made for someone else does not open it.
    from courses.files import link_for

    item = EmployeeDocument.objects.all_tenants().select_related("academy").get()
    assert client.get(link_for(item, other.member)).status_code == 404
    [path] = [p for p in media_files.rglob("*") if p.is_file()]
    with django_capture_on_commit_callbacks(execute=True):
        assert api.delete(f"{BASE}/hr/documents/{found['id']}/").status_code == 204
    assert not path.exists()


def test_documents_count_towards_the_storage_of_the_plan(api, academy, media_files):
    from tenants.selectors import current_usage

    add_to = add(api)
    ok(attach(api, add_to), 201)
    EmployeeDocument.objects.all_tenants().update(size=1024**3)
    assert current_usage(academy)["storage"] == 1


# --- leave --------------------------------------------------------------------------------
def balance(api, employee, name="Casual leave"):
    rows = ok(get(api, f"hr/employees/{employee}/leave-balances"))
    return next(r for r in rows if r["name"] == name)


def ask(client, api, first, last=None, name="Casual leave", **extra):
    body = {"type": named(api, "hr/leave-types", name), "first": first, "last": last or first}
    return post(client, "my-hr/leave", {**body, **extra})


def test_leave_from_asking_to_taking(api, make_hr, academy, mailoutbox):
    worker = make_hr(academy)
    ok(post(api, "hr/holidays", {"name": "Republic Day", "day": "2027-01-26"}), 201)
    # Friday to Wednesday, without the Sunday and the holiday.
    asked = ok(ask(worker, api, "2027-01-22", "2027-01-27", reason="Wedding"), 201)
    assert (asked["days"], asked["status"]) == (4, "requested")
    note = Notification.objects.all_tenants().get(recipient=api.member)
    assert note.title.startswith("To approve")
    now = balance(api, worker.employee)
    assert (now["left"], now["waiting"]) == (12, 4)
    refused(ask(worker, api, "2027-01-27"), "already")
    ok(post(api, f"hr/leave/{asked['id']}/approve"))
    refused(post(api, f"hr/leave/{asked['id']}/approve"), "already")
    assert balance(api, worker.employee)["left"] == 8
    told = Notification.objects.all_tenants().filter(recipient=worker.member)
    assert told.count() == 2  # that it was sent, and that it is approved
    ok(post(worker, f"my-hr/leave/{asked['id']}/cancel"))
    assert balance(api, worker.employee)["left"] == 12


def test_leave_rules(api, make_hr, academy):
    worker = make_hr(academy)
    refused(ask(worker, api, "2027-02-02", "2027-02-01"), "before the first")
    refused(ask(worker, api, "2027-01-24"), "weekly offs")  # a Sunday
    refused(ask(worker, api, "2027-12-30", "2028-01-02"), "next leave year")
    refused(ask(worker, api, "2027-02-01", "2027-02-20"), "Only 12 days")
    refused(ask(worker, api, "2027-02-01", "2027-02-02", half_day=True), "one day")
    refused(ask(worker, api, "2023-02-01"), "outside")
    assert ok(ask(worker, api, "2027-02-01", half_day=True), 201)["days"] == 0.5
    ok(ask(worker, api, "2027-03-01", "2027-03-31", name="Unpaid leave"), 201)  # no limit
    asked = ok(ask(worker, api, "2027-02-02"), 201)["id"]
    assert post(api, f"hr/leave/{asked}/decline").status_code == 400  # say why
    ok(post(api, f"hr/leave/{asked}/decline", {"note": "Exams"}))
    for action in ("approve", "decline"):  # not through their own pages
        r = post(worker, f"my-hr/leave/{asked}/{action}", {"note": "x"})
        assert r.status_code == 403
    other = make_hr(academy)
    assert post(other, f"my-hr/leave/{asked}/cancel").status_code == 404


def test_leave_carries_over_and_past_years_stay(api, make_hr, academy, tenant):
    worker = make_hr(academy)
    with tenant(academy):
        joined = Employee.objects.get(public_id=worker.employee)
        joined.joined_on = date(2026, 7, 1)
        joined.save()
        Employee.objects.filter(pk=joined.pk).update(
            created_at=datetime(2026, 7, 1, tzinfo=ZoneInfo("UTC"))
        )
    casual = named(api, "hr/leave-types", "Casual leave")
    ok(patch(api, f"hr/leave-types/{casual}", {"carry_most": "3"}))
    now = balance(api, worker.employee)
    assert (now["carried"], now["left"]) == (0, 12)  # nothing went on under the old rule
    with tenant(academy):
        LeaveType.objects.get(public_id=casual).allowances.all().delete()
    now = balance(api, worker.employee)
    assert (now["carried"], now["left"]) == (3, 15)  # 6 for half of 2026, and 3 may go on
    body = {"type": casual, "days": "-1.5", "note": "Taken before"}
    ok(post(api, f"hr/employees/{worker.employee}/leave-balances", body))
    assert balance(api, worker.employee)["left"] == 13.5
    ok(patch(api, f"hr/leave-types/{casual}", {"days_a_year": "20"}))
    now = balance(api, worker.employee)
    assert (now["granted"], now["left"]) == (20, 21.5)
    ok(ask(worker, api, "2027-02-01"), 201)
    refused(patch(api, "hr/settings", {"leave_year_month": 4}), "year")


# --- payroll ------------------------------------------------------------------------------
@pytest.fixture
def worker(api, make_hr, academy):
    """Basic 20,000 and HRA 10,000, with PF, and the academy's PF on."""
    ok(patch(api, "hr/settings", {"pf_on": True}))
    client = make_hr(academy)
    pay(api, client.employee, 20000, hra=10000, tds=500)
    body = {"pf_member": True, "uan": "1" * 12, "bank_account": "123456789"}
    ok(patch(api, f"hr/employees/{client.employee}/private", body))
    return client


def books(academy, tenant) -> dict:
    with tenant(academy):
        rows = JournalLine.objects.order_by().values_list("ledger__key")
        found = {a: d - c for a, d, c in rows.annotate(Sum("debit"), Sum("credit"))}
    assert sum(found.values()) == 0
    return {a: v for a, v in found.items() if v}


def test_payroll_from_draft_to_paid(api, worker, academy, tenant):
    run = start(api)
    slip = slip_of(api, run["id"], worker.employee)
    lines = {x["name"]: x["amount"] for x in slip["lines"]}
    assert lines["Provident fund (PF)"] == "2400.00"
    assert (slip["gross"], slip["deductions"], slip["net"]) == ("30000.00", "2900.00", "27100.00")
    assert slip["warnings"] == []
    assert ok(get(worker, "my-hr/payslips"))["count"] == 0  # not before it is approved
    assert get(worker, f"my-hr/payslips/{slip['id']}").status_code == 404
    assert ok(get(api, "accounts/payouts"))["count"] == 0

    done = ok(post(api, f"hr/payroll/{run['id']}/approve"))
    # 2,400 + 1,666 + 734 + 100 EDLI + the minimum charge of 500.
    assert float(done["totals"]["pf_total"]) == 5400 and done["status"] == "approved"
    assert books(academy, tenant) == {
        "salaries": 30000, "employer_pf": 3000, "pf_payable": -2400,
        "employer_pf_payable": -3000, "tds_payable": -500, "salaries_payable": -27100,
    }  # fmt: skip
    own = ok(get(worker, f"my-hr/payslips/{slip['id']}"))
    assert own["net"] == "27100.00" and "warnings" not in own
    assert float(own["to_date"]["tds"]) == 500
    assert Notification.objects.all_tenants().get(recipient=worker.member).link.endswith(slip["id"])

    for url in ("approve", "recalculate"):
        refused(post(api, f"hr/payroll/{run['id']}/{url}"))
    refused(api.delete(f"{BASE}/hr/payroll/{run['id']}/"))
    line = {"kind": "earning", "name": "Bonus", "amount": "1"}
    refused(post(api, f"hr/payslips/{slip['id']}/lines", line))
    item = waiting(api, "salary")
    assert (item["amount"], done["payout"]["status"]) == ("27100.00", "waiting")
    refused(send_money(api, item), "not approved")
    ok(decide(api, item))
    refused(send_money(api, item, paid_on="2027-01-21"), "not come")
    refused(post(api, f"hr/payroll/{run['id']}/reopen", {"note": "x"}), "Accounts has approved")
    ok(send_money(api, item))
    refused(send_money(api, item), "paid")
    refused(post(api, f"hr/payroll/{run['id']}/reopen", {"note": "x"}), "paid")
    assert books(academy, tenant) == {
        "salaries": 30000, "employer_pf": 3000, "pf_payable": -2400,
        "employer_pf_payable": -3000, "tds_payable": -500, "bank": -27100,
    }  # fmt: skip


def test_reopening_undoes_the_books(api, worker, academy, tenant):
    run = start(api)["id"]
    ok(post(api, f"hr/payroll/{run}/approve"))
    assert post(api, f"hr/payroll/{run}/reopen").status_code == 400  # say why
    ok(post(api, f"hr/payroll/{run}/reopen", {"note": "Wrong HRA"}))
    assert books(academy, tenant) == {}
    assert ok(get(worker, "my-hr/payslips"))["count"] == 0
    pay(api, worker.employee, 20000, starts_on="2026-12-01")
    ok(post(api, f"hr/payroll/{run}/recalculate"))
    ok(post(api, f"hr/payroll/{run}/approve"))
    assert books(academy, tenant)["salaries"] == 20000


def test_a_change_after_checking_is_shown_before_approving(api, worker):
    run = start(api)["id"]
    pay(api, worker.employee, 40000, starts_on="2026-12-01")
    refused(post(api, f"hr/payroll/{run}/approve"), "check them")
    found = ok(get(api, f"hr/payroll/{run}"))
    assert found["status"] == "draft" and found["totals"]["gross"] == 40000
    ok(post(api, f"hr/payroll/{run}/approve"))


def test_unpaid_days(api, worker, academy, tenant):
    e = worker.employee
    ok(ask(worker, api, "2026-12-07", "2026-12-08", name="Unpaid leave"), 201)  # only asked for
    sick = {"type": named(api, "hr/leave-types", "Sick leave"), "employee": e}
    unpaid = {"type": named(api, "hr/leave-types", "Unpaid leave"), "employee": e}
    ok(post(api, "hr/leave", {**unpaid, "first": "2026-11-30", "last": "2026-12-01"}), 201)
    half = {**sick, "first": "2026-12-03", "last": "2026-12-03", "half_day": True}
    ok(post(api, "hr/leave", half), 201)
    for day, status in {
        "2026-12-02": "absent",  # 1
        "2026-12-03": "absent",  # half of it is sick leave: 0.5
        "2026-12-04": "half_day",  # 0.5
        "2026-12-06": "absent",  # a Sunday: nothing
        "2026-12-09": "present",
    }.items():
        rows = [{"employee": e, "status": status}]
        ok(post(api, "hr/attendance", {"day": day, "rows": rows}))
    slip = slip_of(api, start(api)["id"], e)
    assert (slip["unpaid_days"], slip["paid_days"]) == (3, 28)
    assert slip["gross"] == "27096.78"  # 20,000 and 10,000 for 28 of 31 days


def test_an_approved_month_is_closed(api, worker, academy):
    e = worker.employee
    asked = ok(ask(worker, api, "2026-12-07", name="Unpaid leave"), 201)["id"]
    run = start(api)["id"]
    ok(post(api, f"hr/payroll/{run}/approve"))
    refused(post(api, f"hr/leave/{asked}/approve"), "December 2026")
    rows = [{"employee": e, "status": "absent"}]
    refused(post(api, "hr/attendance", {"day": "2026-12-09", "rows": rows}), "December 2026")
    body = {"starts_on": "2026-12-01", "lines": [
        {"component": named(api, "hr/pay-components", "Basic"), "amount": "1"}]}  # fmt: skip
    refused(post(api, f"hr/employees/{e}/salaries", body), "later month")
    body = {"left_on": "2026-12-15", "exit_reason": "resigned"}
    refused(post(api, f"hr/employees/{e}/exit", body), "December 2026")
    refused(patch(api, f"hr/employees/{e}", {"joined_on": "2026-12-15"}))
    paid = {"type": named(api, "hr/leave-types", "Sick leave"), "employee": e}
    ok(post(api, "hr/leave", {**paid, "first": "2026-12-10", "last": "2026-12-10"}), 201)


def test_someone_who_joins_or_leaves_in_the_month(api):
    came = add(api, "Came", joined_on="2026-12-17")
    left = add(api, "Left")
    gone = add(api, "Gone")
    for e in (came, left, gone):
        pay(api, e, 31000, starts_on="2026-10-01")
    for e, day in ((left, "2026-12-10"), (gone, "2026-11-30")):
        ok(post(api, f"hr/employees/{e}/exit", {"left_on": day, "exit_reason": "resigned"}))
    add(api, "No salary")
    run = start(api)
    rows = ok(get(api, "hr/payslips", payroll=run["id"]))["results"]
    assert [(r["name"], r["gross"]) for r in rows] == [("Came", "15000.00"), ("Left", "10000.00")]
    assert run["without_salary"] == 1


def test_lines_by_hand_are_kept(api, worker):
    run = start(api)["id"]
    slip = slip_of(api, run, worker.employee)
    add_line = f"hr/payslips/{slip['id']}/lines"
    ok(post(api, add_line, {"kind": "earning", "name": "Bonus", "amount": "1000"}), 201)
    ok(post(api, add_line, {"kind": "deduction", "name": "Advance", "amount": "300"}), 201)
    ok(post(api, f"hr/payroll/{run}/recalculate"))
    slip = slip_of(api, run, worker.employee)
    assert slip["net"] == "27800.00"
    by_name = {x["name"]: x for x in slip["lines"]}
    url = f"{BASE}/hr/payslips/{slip['id']}/lines"
    assert api.delete(f"{url}/{by_name['Basic']['id']}/").status_code == 409
    found = ok(api.delete(f"{url}/{by_name['Bonus']['id']}/"))
    assert found["net"] == "26800.00"
    body = {"kind": "deduction", "name": "Too much", "amount": "90000"}
    found = ok(post(api, f"hr/payslips/{slip['id']}/lines", body), 201)
    assert "more than the pay" in " ".join(found["warnings"])
    refused(post(api, f"hr/payroll/{run}/approve"), "more than the pay")


def test_which_months(api, worker):
    refused(post(api, "hr/payroll", {"month": "2026-09-01"}), "October 2026")
    refused(post(api, "hr/payroll", {"month": "2027-02-01"}), "not begun")
    start(api)
    refused(post(api, "hr/payroll", {"month": "2026-12-20"}), "already")


def test_the_register_is_safe_to_open(api, worker, make_hr, academy):
    bad = add(api, "=HYPERLINK(1)", salary=15000)
    run = start(api)["id"]
    found = ok(get(api, f"hr/payroll/{run}/register"))
    assert found["name"] == "payroll-2026-12.csv"
    assert "'=HYPERLINK(1)" in found["text"] and '""123456789""' in found["text"]
    assert AuditLog.objects.filter(action="payroll.downloaded").exists()
    viewer = make_hr(academy, "payroll.view")
    assert get(viewer, f"hr/payroll/{run}/register").status_code == 403
    assert bad


# --- expense claims --------------------------------------------------------------------------
def spend(client, api, amount="500", **extra):
    body = {
        "category": named(api, "hr/expense-categories", "Travel"), "spent_on": "2026-12-10",
        "amount": amount, "about": "Taxi to the exam hall", **extra,
    }  # fmt: skip
    return client.post(f"{BASE}/my-hr/expenses/", body)


def test_a_claim_paid_by_itself(api, worker, make_hr, academy, tenant, media_files, client):
    receipt = SimpleUploadedFile("taxi.pdf", b"%PDF-1.4 x")
    claim = ok(spend(worker, api, receipts=[receipt]), 201)
    assert len(claim["receipts"]) == 1
    url = f"hr/expenses/{claim['id']}"
    refused(post(api, f"{url}/approve", {"amount": "600"}), "more than")
    refused(post(api, f"{url}/approve", {"amount": "400"}), "why")
    assert ok(get(api, "accounts/payouts"))["count"] == 0
    ok(post(api, f"{url}/approve", {"amount": "400", "note": "No tips"}))
    assert books(academy, tenant) == {"staff_expenses": 400, "claims_payable": -400}
    [shown] = ok(get(api, "hr/expenses", show="to_pay"))["results"]
    assert client.get(shown["receipts"][0]["link"]).status_code == 200
    through_accounts(api, "claim", method="cash")
    assert books(academy, tenant) == {"staff_expenses": 400, "cash": -400}
    refused(post(api, f"{url}/decline", {"note": "x"}))
    refused(post(worker, f"my-hr/expenses/{claim['id']}/withdraw"))


def test_a_claim_paid_with_the_salary(api, worker, academy, tenant):
    claim = ok(spend(worker, api), 201)["id"]
    ok(post(api, f"hr/expenses/{claim}/approve", {"with_salary": True}))
    run = start(api)["id"]
    slip = slip_of(api, run, worker.employee)
    assert (slip["reimbursed"], slip["net"]) == ("500.00", "27600.00")
    ok(post(api, f"hr/payroll/{run}/approve"))
    refused(post(api, f"hr/expenses/{claim}/send"), "payroll")
    refused(post(api, f"hr/expenses/{claim}/decline", {"note": "x"}), "payroll")
    through_accounts(api, "salary")
    [found] = ok(get(worker, "my-hr/expenses"))["results"]
    assert (found["status"], found["payroll_month"]) == ("paid", "2026-12-01")
    now = books(academy, tenant)
    assert now["bank"] == -27600 and "claims_payable" not in now


def test_taking_back_an_approval(api, worker, academy, tenant):
    claim = ok(spend(worker, api), 201)["id"]
    ok(post(api, f"hr/expenses/{claim}/approve", {"with_salary": True}))
    run = start(api)["id"]
    ok(post(api, f"hr/expenses/{claim}/decline", {"note": "Twice"}))
    assert books(academy, tenant) == {}
    refused(post(api, f"hr/payroll/{run}/approve"), "check them")
    assert slip_of(api, run, worker.employee)["reimbursed"] == "0.00"


def test_claim_limits(api, worker, make_hr, academy):
    travel = named(api, "hr/expense-categories", "Travel")
    ok(patch(api, f"hr/expense-categories/{travel}", {"most": "300"}))
    refused(spend(worker, api), "300")
    refused(spend(worker, api, "100", spent_on="2027-01-21"), "not come yet")
    claim = ok(spend(worker, api, "100"), 201)["id"]
    assert post(make_hr(academy), f"my-hr/expenses/{claim}/withdraw").status_code == 404
    assert post(worker, f"my-hr/expenses/{claim}/approve").status_code == 403
    ok(post(worker, f"my-hr/expenses/{claim}/withdraw"))
    refused(api.delete(f"{BASE}/hr/expense-categories/{travel}/"), "in use")


# --- leaving and gratuity ------------------------------------------------------------------
def test_leaving_and_gratuity(api, academy, tenant):
    e = add(api, salary=26000)
    found = ok(get(api, f"hr/employees/{e}/gratuity"))
    assert (found["years"], found["amount"], found["is_due"]) == ("7", "105000", True)
    give = {**PAID, "amount": "105000"}
    refused(post(api, f"hr/employees/{e}/gratuity", give), "last day")
    ok(post(api, f"hr/employees/{e}/exit", {"left_on": "2026-12-31", "exit_reason": "resigned"}))
    refused(post(api, f"hr/employees/{e}/gratuity", {**give, "amount": "1"}), "why")
    give = {"amount": "105000"}
    done = ok(post(api, f"hr/employees/{e}/gratuity", give), 201)
    assert (done["paid"], done["payout"]["can_take_back"]) == (None, True)
    through_accounts(api, "gratuity")
    done = ok(get(api, f"hr/employees/{e}/gratuity"))
    assert done["paid"]["amount"] == "105000.00"
    refused(post(api, f"hr/employees/{e}/gratuity", give), "already")
    refused(post(api, f"hr/employees/{e}/undo-exit"), "gratuity")
    assert books(academy, tenant) == {"gratuity": 105000, "bank": -105000}
    assert ok(get(api, "hr/employees", show="left"))["count"] == 1
    assert ok(get(api, "hr/gratuity", show="left"))["results"][0]["paid"]


def test_leaving_can_close_the_sign_in(api, make_hr, academy):
    worker = make_hr(academy)
    url = f"hr/employees/{worker.employee}"
    body = {"left_on": "2027-01-31", "exit_reason": "resigned", "suspend": True}
    refused(post(api, f"{url}/exit", body), "still to come")
    ok(post(api, f"{url}/exit", {**body, "left_on": "2027-01-19"}))
    assert Membership.objects.all_tenants().get(pk=worker.member.pk).status == "suspended"
    assert ok(post(api, f"{url}/undo-exit"))["left_on"] is None


# --- set-up, attendance and speed ----------------------------------------------------------
def test_set_up(api):
    basic = named(api, "hr/pay-components", "Basic")
    e = add(api, salary=10000)
    refused(patch(api, f"hr/pay-components/{basic}", {"is_wage": False}), "already")
    ok(patch(api, f"hr/pay-components/{basic}", {"name": "Basic pay"}))
    refused(api.delete(f"{BASE}/hr/pay-components/{basic}/"), "in use")
    refused(
        post(api, "hr/departments", {"name": "A"}) and post(api, "hr/departments", {"name": "A"})
    )
    assert patch(api, "hr/settings", {"pf_rate": "120"}).status_code == 400
    assert patch(api, "hr/settings", {"week_off": list(range(7))}).status_code == 400
    found = ok(patch(api, "hr/settings", {"week_off": [6, 5]}))
    assert found["week_off"] == [5, 6] and found["pf_ceiling"] == "25000.00"
    assert e


def test_attendance_register(api, worker, academy, tenant):
    day = ok(get(api, "hr/attendance", day="2027-01-19"))
    assert day["count"] == 1 and not day["is_off"]  # the owner was added today
    assert ok(get(api, "hr/attendance", day="2027-01-17"))["is_off"]
    assert get(api, "hr/attendance", day="x").status_code == 400
    rows = [{"employee": worker.employee, "status": "absent"}]
    assert ok(post(api, "hr/attendance", {"day": "2027-01-19", "rows": rows}))["changed"] == 1
    assert ok(post(api, "hr/attendance", {"day": "2027-01-19", "rows": rows}))["changed"] == 0
    refused(post(api, "hr/attendance", {"day": "2027-01-21", "rows": rows}), "not come")
    rows[0]["status"] = ""
    ok(post(api, "hr/attendance", {"day": "2027-01-19", "rows": rows}))
    with tenant(academy):
        assert Attendance.objects.count() == 0


def queries(work) -> int:
    with CaptureQueriesContext(
        connection,
    ) as seen:
        work()
    return len(seen)


def test_query_counts_do_not_grow(api, make_hr, academy, media_files):
    def more():
        for _ in range(3):
            client = make_hr(academy)
            pay(api, client.employee, 20000)
            ok(attach(api, client.employee), 201)
            ok(ask(client, api, "2027-02-01"), 201)
            ok(spend(client, api, receipts=[SimpleUploadedFile("a.pdf", b"%PDF-1")]), 201)

    more()
    run = start(api)["id"]
    urls = [
        "hr/employees", "hr/employees/summary", "hr/documents", "hr/leave", "hr/attendance",
        "hr/expenses", "hr/payroll", f"hr/payroll/{run}", "hr/payslips", "hr/gratuity",
        "hr/dashboard", "hr/departments", f"hr/payroll/{run}/register",
    ]  # fmt: skip

    def measure():
        cost = {u: queries(lambda u=u: ok(get(api, u))) for u in urls}
        cost["build"] = queries(lambda: ok(post(api, f"hr/payroll/{run}/recalculate")))
        return cost

    measure()  # fills the caches
    before = measure()
    more()
    assert measure() == before


def test_lists_are_paged(api, academy, tenant):
    with tenant(academy):
        Employee.objects.bulk_create(
            Employee(academy=academy, full_name=f"P{n}", code=f"P{n}", joined_on=date(2026, 1, 1))
            for n in range(25)
        )
    for url in ("hr/employees", "hr/gratuity", "hr/attendance"):
        found = ok(get(api, url))
        assert (found["count"], len(found["results"])) == (26, 20), url


def test_my_overview(worker, api):
    found = ok(get(worker, "my-hr"))
    assert found["private"]["bank_account"] == "123456789"
    assert {b["name"] for b in found["balances"]} == {"Casual leave", "Sick leave"}
    assert found["payslip"] is None
    assert ok(get(worker, "me"))["is_employee"] is True
