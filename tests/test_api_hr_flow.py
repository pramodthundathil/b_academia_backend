# ruff: noqa: F811 - fixtures shared with test_api_hr
"""Approvals by role, requests, loans, leaving and letters."""

from datetime import timedelta

import pytest

from hr import approvals, daily
from hr.models import Approval, Employee, EmployeeDocument, HrSettings
from ledger.models import JournalLine
from notifications.models import Notification
from rbac.models import Role
from tests.test_api_hr import (  # noqa: F401
    NOW,
    _today,
    add,
    get,
    make_hr,
    named,
    ok,
    patch,
    pay,
    post,
    refused,
    slip_of,
    start,
    through_accounts,
)

PAID = {"paid_on": "2027-01-15", "method": "bank"}


def put(api, url, body):
    return api.put(f"/api/v1/{url}/", body, format="json")


def delete(api, url):
    return api.delete(f"/api/v1/{url}/")


def ask_leave(worker, api, first="2027-02-01", last=None):
    body = {"type": named(api, "hr/leave-types", "Casual leave"), "first": first}
    return ok(post(worker, "my-hr/leave", {**body, "last": last or first, "reason": "Trip"}), 201)


def claim(worker, api, amount="500"):
    kind = named(api, "hr/expense-categories", "Travel")
    body = {"category": kind, "spent_on": "2027-01-10", "amount": amount, "about": "Bus"}
    return ok(post(worker, "my-hr/expenses", body), 201)


def titles(member, tenant):
    with tenant(member.academy):
        rows = Notification.objects.filter(recipient=member).order_by("id")
        return list(rows.values_list("title", flat=True))


def inbox(client):
    return ok(get(client, "my-hr/approvals"))["results"]


def role_id(client):
    return str(client.member.role.public_id)


def rule(api, kind, *steps):
    return ok(put(api, "hr/approval-rules", {"kind": kind, "steps": list(steps)}))


@pytest.fixture
def boss(make_hr, academy, api):
    return make_hr(academy)


@pytest.fixture
def worker(api_for, make_member, tenant, academy, boss):
    """Someone who reports to `boss`, with a role of their own."""
    with tenant(academy):
        role = Role.objects.create(academy=academy, name="Worker", base_type="custom")
        client = api_for(academy, make_member(academy, "custom", role=role))
        found, _ = Employee.objects.get_or_create(
            membership=client.member,
            defaults={"academy": academy, "code": "W1", "joined_on": "2026-01-01"},
        )
        found.manager = Employee.objects.get(public_id=boss.employee)
        found.joined_on = "2026-01-01"
        found.save()
        client.employee = str(found.public_id)
    return client


# --- approvals ---------------------------
def test_two_steps_by_manager_and_role(api, boss, worker, make_hr, academy, tenant):
    hr_person = make_hr(academy, "hr_request.view")
    rule(api, "leave", {"who": "manager"}, {"who": "role", "role": role_id(hr_person)})
    asked = ask_leave(worker, api)
    assert asked["approval"]["waiting_for"] == ok(get(api, f"hr/employees/{boss.employee}"))["name"]
    # Both sides hear of it.
    assert titles(worker.member, tenant) == ["Leave: sent"]
    assert titles(boss.member, tenant)[-1].startswith("To approve")
    assert inbox(hr_person) == [] and len(inbox(boss)) == 1
    [row] = inbox(boss)
    about = ok(get(boss, f"my-hr/approvals/{row['approval']['id']}"))
    assert about["left"] == 11 or about["left"] == 12
    one = f"my-hr/approvals/{row['approval']['id']}"
    assert post(hr_person, f"{one}/approve").status_code == 404  # not their turn yet
    assert post(worker, f"{one}/approve").status_code == 404
    assert ok(post(boss, f"{one}/approve", {"note": "Fine"}))["status"] == "waiting"
    assert inbox(boss) == [] and len(inbox(hr_person)) == 1
    assert ok(post(hr_person, f"{one}/approve"))["status"] == "approved"
    [row] = ok(get(worker, "my-hr/leave"))["results"]
    assert row["status"] == "approved"
    assert [x["status"] for x in row["approval"]["steps"]] == ["approved", "approved"]
    assert titles(worker.member, tenant)[1:] == [
        "Leave: one step further",
        "Leave approved: 1 Feb 2027",
    ]
    assert "Leave approved" in titles(boss.member, tenant)[-1]  # the earlier step hears it too
    [done] = ok(get(boss, "my-hr/approvals", show="decided"))["results"]
    assert (done["status"], done["result"]) == ("approved", "approved")


def test_decline_ends_it_and_says_why(api, boss, worker, make_hr, academy, tenant):
    second = make_hr(academy, "hr_request.view")
    rule(api, "leave", {"who": "manager"}, {"who": "role", "role": role_id(second)})
    asked = ask_leave(worker, api)
    one = f"my-hr/approvals/{asked['approval']['id']}"
    assert post(boss, f"{one}/decline").status_code == 400
    assert ok(post(boss, f"{one}/decline", {"note": "Exams"}))["status"] == "declined"
    assert inbox(second) == []
    assert titles(worker.member, tenant)[-1].startswith("Leave declined")


def test_steps_above_an_amount_and_lower_amounts(api, boss, worker, make_hr, academy):
    money = make_hr(academy, "payroll.view")
    rule(
        api, "expense", {"who": "manager"},
        {"who": "role", "role": role_id(money), "above": "1000"},
    )  # fmt: skip
    small, big = claim(worker, api, "1000"), claim(worker, api, "1500")
    assert len(small["approval"]["steps"]) == 1 and len(big["approval"]["steps"]) == 2
    one = f"my-hr/approvals/{big['approval']['id']}"
    refused(post(boss, f"{one}/approve", {"amount": "1200"}), "why")
    ok(post(boss, f"{one}/approve", {"amount": "1200", "note": "Taxi not covered"}))
    ok(post(money, f"{one}/approve", {"with_salary": True}))
    rows = {r["id"]: r for r in ok(get(worker, "my-hr/expenses"))["results"]}
    found = rows[big["id"]]
    assert (found["status"], found["approved_amount"]) == ("approved", "1200.00")
    assert found["with_salary"] and "Taxi" in found["decision_note"]


def test_without_steps_the_permission_decides(api, worker, make_hr, academy):
    decider = make_hr(academy, "staff_leave.decide")
    asked = ask_leave(worker, api)
    assert len(inbox(decider)) == 1 and len(inbox(api)) == 1
    ok(post(decider, f"my-hr/approvals/{asked['approval']['id']}/approve"))
    assert inbox(api) == []
    refused(post(api, f"hr/leave/{asked['id']}/approve"), "already")


def test_who_cannot_be_asked_is_skipped(api, boss, worker, academy, tenant):
    rule(
        api,
        "leave",
        {"who": "head"},
        {"who": "manager"},
        {"who": "person", "person": boss.employee},
    )
    asked = ask_leave(worker, api)  # no department, and the boss only once
    assert len(asked["approval"]["steps"]) == 1
    with tenant(academy):
        boss.member.status = "suspended"
        boss.member.save()
    again = ask_leave(worker, api, "2027-02-03")
    assert again["approval"]["waiting_for"] == "HR"


def test_the_rule_of_others_and_own_requests(api, boss, worker, tenant, academy):
    rule(api, "leave", {"who": "manager"})
    asked = ask_leave(worker, api)
    # The admin may step in for others. The worker cannot decide about themselves.
    ok(post(api, f"hr/leave/{asked['id']}/approve"))
    with tenant(academy):
        me = Employee.objects.get(public_id=boss.employee)
        me.manager = None
        me.save()
    own = ask_leave(boss, api)
    assert own["approval"]["waiting_for"] == "HR"
    assert post(boss, f"my-hr/approvals/{own['approval']['id']}/approve").status_code == 404


def test_rules_need_someone_who_can_sign_in(api, academy, tenant, make_hr):
    driver = add(api, "Driver")
    body = {"kind": "leave", "steps": [{"who": "person", "person": driver}]}
    refused(put(api, "hr/approval-rules", body), "sign in")
    assert (
        put(api, "hr/approval-rules", {"kind": "leave", "steps": [{"who": "role"}]}).status_code
        == 400
    )
    with tenant(academy):
        student = str(Role.objects.get(base_type="student").public_id)
    body = {"kind": "leave", "steps": [{"who": "role", "role": student}]}
    refused(put(api, "hr/approval-rules", body), "Students")
    assert put(make_hr(academy, "staff.view"), "hr/approval-rules", body).status_code == 403


def test_withdrawing_tells_who_it_waited_for(api, boss, worker, tenant):
    rule(api, "expense", {"who": "manager"})
    asked = claim(worker, api)
    ok(post(worker, f"my-hr/expenses/{asked['id']}/withdraw"))
    assert titles(boss.member, tenant)[-1].startswith("Withdrawn")
    assert inbox(boss) == []


def test_daily_reminders(api, boss, worker, academy, tenant, monkeypatch):
    rule(api, "leave", {"who": "manager"})
    asked = ask_leave(worker, api)
    with tenant(academy):
        Approval.objects.filter(public_id=asked["approval"]["id"]).update(
            updated_at=NOW - timedelta(days=3)
        )
        Employee.objects.filter(public_id=worker.employee).update(
            probation_ends_on=NOW.date() + timedelta(days=7)
        )
    assert daily.run() == 1
    assert titles(boss.member, tenant)[-1].startswith("Still waiting for you")
    assert titles(worker.member, tenant)[-1] == "Leave: still waiting"
    assert any("probation ends" in x for x in titles(api.member, tenant))
    assert daily.run() == 0  # once a day
    with tenant(academy):
        HrSettings.objects.update(told_on=None)
    before = len(titles(boss.member, tenant))
    daily.run()
    assert len(titles(boss.member, tenant)) == before  # asked again only after two more days
    monkeypatch.setattr("hr.rules.timezone.now", lambda: NOW.replace(hour=7))
    with tenant(academy):
        HrSettings.objects.update(told_on=None)
    assert daily.run() == 0


def test_receipts_open_for_who_decides(
    api,
    boss,
    worker,
    make_hr,
    academy,
    client,
    settings,
    tmp_path,
):
    settings.MEDIA_ROOT = tmp_path
    from django.core.files.uploadedfile import SimpleUploadedFile

    rule(api, "expense", {"who": "manager"})
    kind = named(api, "hr/expense-categories", "Travel")
    body = {"category": kind, "spent_on": "2027-01-10", "amount": "5", "about": "Bus",
            "receipts": [SimpleUploadedFile("a.txt", b"bill")]}  # fmt: skip
    asked = ok(worker.post("/api/v1/my-hr/expenses/", body, format="multipart"), 201)
    about = ok(get(boss, f"my-hr/approvals/{asked['approval']['id']}"))
    link = about["receipts"][0]["link"]
    assert client.get(link).status_code == 200
    from courses import files
    from hr.models import ExpenseReceipt

    other = make_hr(academy)
    receipt = ExpenseReceipt.objects.all_tenants().get()
    assert client.get(files.link_for(receipt, other.member)).status_code == 404


def test_inbox_queries_do_not_grow(api, boss, worker, django_assert_max_num_queries):
    rule(api, "expense", {"who": "manager"})
    for n in range(8):
        claim(worker, api, str(100 + n))
    get(boss, "my-hr/approvals")
    with django_assert_max_num_queries(12):
        assert len(inbox(boss)) == 8
    with django_assert_max_num_queries(14):
        assert len(ok(get(api, "hr/expenses"))["results"]) == 8


# --- requests ---------------------------
def send(worker, kind, **data):
    return ok(post(worker, "my-hr/requests", {"kind": kind, **data}), 201)


def agree(api, asked, **terms):
    return ok(post(api, f"my-hr/approvals/{asked['approval']['id']}/approve", terms))


def test_change_of_details(api, boss, worker, academy, tenant, make_hr):
    rule(api, "profile", {"who": "manager"})
    changes = {"bank_account": "12345678901", "date_of_birth": "1990-05-01"}
    assert (
        post(
            worker, "my-hr/requests", {"kind": "profile", "changes": {"pf_member": True}}
        ).status_code
        == 400
    )
    assert (
        post(worker, "my-hr/requests", {"kind": "profile", "changes": {"pan": "x"}}).status_code
        == 400
    )
    asked = send(worker, "profile", changes=changes)
    seen = ok(get(boss, f"my-hr/approvals/{asked['approval']['id']}"))["request"]
    assert seen["data"]["changes"]["bank_account"] == "12345678901"
    viewer = make_hr(academy, "hr_request.view")
    [row] = ok(get(viewer, "hr/requests"))["results"]
    assert row["data"]["changes"] == {"bank_account": "", "date_of_birth": ""}
    agree(boss, asked)
    private = ok(get(api, f"hr/employees/{worker.employee}/private"))
    assert (private["bank_account"], private["date_of_birth"]) == ("12345678901", "1990-05-01")
    [row] = ok(get(worker, "my-hr/requests"))["results"]
    assert row["data"]["changes"]["bank_account"] == ""  # kept in one place only


def test_resignation_sets_the_last_day(api, worker):
    options = ok(get(worker, "my-hr/requests/options"))
    assert options["notice_ends"] == "2027-02-19"
    asked = send(worker, "resignation", day="2027-02-19", reason="Moving")
    refused(
        post(worker, "my-hr/requests", {"kind": "resignation", "day": "2027-02-19", "reason": "x"}),
        "already",
    )
    agree(api, asked, day="2027-02-10")
    found = ok(get(api, f"hr/employees/{worker.employee}"))
    assert (found["left_on"], found["exit_reason"]) == ("2027-02-10", "resigned")
    open_tasks = ok(get(api, "hr/tasks", employee=worker.employee, when="leaving"))
    assert open_tasks["count"] == 5


def test_overtime_is_paid_with_the_salary(api, worker):
    pay(api, worker.employee, "26000", "2026-01-01")
    asked = send(worker, "overtime", day="2027-01-18", hours="2", reason="Exam")
    agree(api, asked)
    [extra] = ok(get(api, "hr/extras", month="2027-01-01"))["results"]
    assert extra["amount"] == "500.00"  # 26000 / 26 / 8 is 125 an hour, twice, for two hours
    run = start(api, "2027-01-01")
    assert ok(get(api, "hr/payslips", payroll=run["id"]))["results"][0]["gross"] == "26500.00"


def test_attendance_correction_and_check_in(api, worker, academy):
    refused(post(worker, "my-hr/attendance"), "does not use")
    ok(patch(api, "hr/settings", {"check_in_on": True, "check_in_place": True}))
    shift = {"name": "Day", "starts": "09:00", "ends": "17:00", "grace": 10}
    shift = ok(post(api, "hr/shifts", shift), 201)["id"]
    ok(patch(api, f"hr/employees/{worker.employee}", {"shift": shift}))
    refused(post(worker, "my-hr/attendance"), "location")
    assert ok(post(worker, "my-hr/attendance", {"place": "9.93,76.26"}))["late"] == 180
    r = worker.post("/api/v1/my-hr/attendance/?out=1", {"place": "9.93,76.26"}, format="json")
    assert ok(r)["out_at"]
    days = ok(get(worker, "my-hr/attendance", month="2027-01-01"))
    assert len(days) == 31 and days[19]["late"] == 180
    asked = send(
        worker, "attendance", day="2027-01-20", status="present", in_time="09:05",
        out_time="17:00", reason="Forgot",
    )  # fmt: skip
    agree(api, asked)
    day = ok(get(api, f"hr/employees/{worker.employee}/attendance", month="2027-01-01"))[19]
    assert (day["status"], day["late"], day["early"]) == ("present", 0, 0)


# --- loans ---------------------------
def journal(account):
    rows = JournalLine.objects.all_tenants().filter(ledger__key=account)
    return sum(x.debit - x.credit for x in rows)


def test_loan_from_asking_to_paid_back(api, worker, make_hr, academy):
    pay(api, worker.employee, "20000", "2026-01-01")
    asked = send(worker, "loan", amount="10000", months=3, day="2027-01-15", reason="Rent")
    viewer = make_hr(academy, "hr_request.view")
    assert ok(get(viewer, "hr/requests"))["count"] == 0  # loans need their own permission
    agree(api, asked, amount="9000")
    [loan] = ok(get(api, "hr/loans", show="to_give"))["results"]
    assert (loan["amount"], loan["instalment"]) == ("9000.00", "3000.00")
    one = f"hr/loans/{loan['id']}"
    through_accounts(api, "loan", **PAID)
    assert journal("staff_loans") == 9000
    run = start(api, "2027-01-01")
    slip = slip_of(api, run["id"], worker.employee)
    assert slip["net"] == "17000.00"
    ok(post(api, f"hr/payroll/{run['id']}/approve"))
    assert ok(get(worker, "my-hr/loans"))["results"][0]["left"] == "6000.00"
    assert journal("staff_loans") == 6000
    ok(post(api, f"hr/payroll/{run['id']}/reopen", {"note": "Mistake"}))
    assert ok(get(api, one))["left"] == "9000.00" and journal("staff_loans") == 9000
    refused(post(api, f"{one}/pay-back", {**PAID, "amount": "9001"}), "Only")
    ok(post(api, f"{one}/pay-back", {**PAID, "amount": "9000"}))
    refused(post(api, f"hr/payroll/{run['id']}/approve"), "check them and approve again")
    assert slip_of(api, run["id"], worker.employee)["net"] == "20000.00"
    assert ok(get(api, one))["repayments"][0]["how"] == "Bank transfer"


def test_instalment_never_makes_pay_negative(api, worker):
    pay(api, worker.employee, "1000", "2026-01-01")
    body = {"employee": worker.employee, "amount": "5000", "months": 1, "starts_on": "2027-01-01"}
    loan = ok(post(api, "hr/loans", body), 201)
    through_accounts(api, "loan", **PAID)
    refused_ = delete(api, f"hr/loans/{loan['id']}")
    refused(refused_, "given already")
    run = start(api, "2027-01-01")
    slip = slip_of(api, run["id"], worker.employee)
    assert slip["net"] == "0.00" and "too low" in " ".join(slip["warnings"])


def test_bonus_for_many_and_arrears(api, worker):
    pay(api, worker.employee, "20000", "2026-01-01")
    other = add(api, "Meera", "10000")
    ok(post(api, "hr/extras", {
        "employees": [worker.employee, other], "month": "2026-12-05", "kind": "earning",
        "name": "Bonus", "amount": "1000",
    }), 201)  # fmt: skip
    run = start(api)
    assert slip_of(api, run["id"], other)["gross"] == "11000.00"
    ok(post(api, f"hr/payroll/{run['id']}/approve"))
    refused(post(api, "hr/extras", {
        "employees": [other], "month": "2026-12-01", "kind": "earning", "name": "x", "amount": "1",
    }), "approved")  # fmt: skip
    basic = named(api, "hr/pay-components", "Basic")
    ok(post(api, f"hr/employees/{other}/salaries", {
        "starts_on": "2027-01-01", "counts_from": "2026-12-01",
        "lines": [{"component": basic, "amount": "12000"}],
    }), 201)  # fmt: skip
    [extra] = ok(get(api, "hr/extras", month="2027-01-01"))["results"]
    assert (extra["name"], extra["amount"]) == ("Arrears from Dec 2026", "2000.00")


# --- joining and leaving ---------------------------
def test_confirm_history_and_lists(api, worker):
    dept = ok(post(api, "hr/departments", {"name": "Music"}), 201)["id"]
    ok(patch(api, f"hr/employees/{worker.employee}", {
        "type": "probation", "probation_ends_on": "2027-01-31", "department": dept,
    }))  # fmt: skip
    assert ok(get(api, "hr/employees", show="probation_ending"))["count"] == 1
    ok(post(api, f"hr/employees/{worker.employee}/confirm", {"day": "2027-01-20"}))
    refused(post(api, f"hr/employees/{worker.employee}/confirm", {"day": "2027-01-20"}), "already")
    rows = ok(get(api, "hr/history", employee=worker.employee))["results"]
    assert [r["what"] for r in rows][0] == "Confirmed"
    assert {"Department", "Employment"} <= {r["what"] for r in rows}
    old = add(api, "Here for years")
    assert ok(get(api, "hr/tasks", employee=old))["count"] == 0
    new = add(api, "New person", joined_on="2027-01-10")
    tasks = ok(get(api, "hr/tasks", employee=new))["results"]
    assert len(tasks) == 6
    assert ok(post(api, f"hr/tasks/{tasks[0]['id']}/tick"))["done_by"]
    assert ok(get(api, "hr/tasks", employee=new, show="open"))["count"] == 5


def leave_work(api, employee, day="2027-01-15"):
    ok(post(api, f"hr/employees/{employee}/exit", {"left_on": day, "exit_reason": "resigned"}))


def test_final_settlement(api, tenant, academy):
    person = add(api, "Meera", "26000")
    casual = named(api, "hr/leave-types", "Casual leave")
    ok(patch(api, f"hr/leave-types/{casual}", {"pays_out": True}))
    body = {"employee": person, "amount": "5000", "months": 5, "starts_on": "2027-03-01"}
    loan = ok(post(api, "hr/loans", body), 201)["id"]
    through_accounts(api, "loan", paid_on="2027-01-10")
    leave_work(api, person)
    one = f"hr/leavers/{person}"
    found = ok(post(api, f"{one}/start"))
    lines = {x["source"]: x for x in found["found"]["lines"]}
    assert lines["gratuity"]["amount"] == "105000.00"  # 15 days' wages for each of 7 years
    assert lines["loan"]["amount"] == "5000.00" and "leave" in lines
    assert any("last salary" in x for x in found["to_check"])
    found = ok(
        post(api, f"{one}/lines", {"kind": "deduction", "name": "Lost key", "amount": "100"})
    )
    hand = next(x for x in found["found"]["lines"] if x["source"] == "hand")
    found = ok(post(api, f"{one}/start"))  # worked out again, and the line by hand stays
    assert any(x["id"] == hand["id"] for x in found["found"]["lines"])
    refused(post(api, f"{one}/pay", PAID), "Send this to Accounts")
    assert ok(post(api, f"{one}/send"))["payout"]["status"] == "waiting"
    refused(post(api, f"{one}/start"), "with Accounts")
    through_accounts(api, "settlement", paid_on="2027-01-18")
    paid = ok(get(api, one))
    assert paid["found"]["paid_on"] == "2027-01-18"
    assert ok(get(api, f"hr/loans/{loan}"))["left"] == "0.00"
    assert (
        journal("staff_loans") == 0
        and sum(x.debit - x.credit for x in JournalLine.objects.all_tenants()) == 0
    )
    assert ok(get(api, f"hr/employees/{person}/gratuity"))["paid"]["amount"] == "105000.00"
    refused(post(api, f"{one}/pay", PAID), "already")
    refused(post(api, f"hr/employees/{person}/undo-exit"), "paid")
    assert ok(get(api, "hr/leavers", show="settled"))["count"] == 1


def test_letters(api, worker, make_hr, academy):
    template = named(api, "hr/letter-templates", "Salary certificate")
    pay(api, worker.employee, "20000", "2026-01-01")
    clerk = make_hr(academy, "letter.manage")
    filled = ok(post(clerk, "hr/letters/fill", {"employee": worker.employee, "template": template}))
    assert "20,000.00" not in filled["body"] and "____" in filled["body"]
    filled = ok(post(api, "hr/letters/fill", {"employee": worker.employee, "template": template}))
    assert "20,000.00" in filled["body"]
    body = {"employee": worker.employee, "title": filled["title"], "day": "2027-01-20",
            "body": filled["body"] + "<script>alert(1)</script>"}  # fmt: skip
    letter = ok(post(clerk, "hr/letters", body), 201)
    assert letter["number"] == 1 and "script" not in letter["body"]
    assert ok(get(worker, f"my-hr/letters/{letter['id']}"))["title"] == "Salary certificate"
    other = make_hr(academy)
    assert get(other, f"my-hr/letters/{letter['id']}").status_code == 404
    bad = post(api, "hr/letter-templates", {"name": "X", "body": "<p>{bank_account}</p>"})
    assert bad.status_code == 400


# --- borders ---------------------------
PAGES = [
    "hr/requests", "hr/loans", "hr/extras", "hr/leavers", "hr/tasks", "hr/task-templates",
    "hr/history", "hr/letter-templates", "hr/letters", "hr/shifts", "hr/approval-rules",
    "hr/reports",
]  # fmt: skip


def test_other_academies_and_people_without_permission(
    api, worker, make_academy, api_for, make_hr, academy
):
    asked = send(worker, "loan", amount="100", months=1, day="2027-02-01")
    loan = ok(post(api, "hr/loans", {
        "employee": worker.employee, "amount": "10", "months": 1, "starts_on": "2027-02-01",
    }), 201)["id"]  # fmt: skip
    other = api_for(make_academy(2))
    assert ok(get(other, "hr/requests"))["count"] == 0 and ok(get(other, "hr/loans"))["count"] == 0
    assert get(other, f"hr/loans/{loan}").status_code == 404
    assert post(other, f"my-hr/approvals/{asked['approval']['id']}/approve").status_code == 404
    body = {"kind": "leave", "steps": [{"who": "person", "person": worker.employee}]}
    assert put(other, "hr/approval-rules", body).status_code == 400
    nobody = make_hr(academy)
    for page in PAGES:
        allowed = page in ("hr/shifts", "hr/task-templates")
        assert get(nobody, page).status_code == 403, (page, allowed)
        ok(get(api, page))
    student = api_for(academy, "student")
    assert inbox(student) == []
    assert get(student, "my-hr/requests").status_code == 404


def test_overview_and_dashboard(api, worker, tenant, academy):
    ask_leave(worker, api)
    with tenant(academy):
        Employee.objects.filter(public_id=worker.employee).update(date_of_birth="1990-01-22")
        assert EmployeeDocument.objects.count() == 0
        assert approvals.waiting_for(api.member).count() == 1
    mine = ok(get(worker, "my-hr"))
    assert mine["celebrations"][0]["day"] == "2027-01-22" and mine["to_approve"] == 0
    assert "1990" not in str(mine["celebrations"])
    assert ok(get(api, "hr/dashboard"))["numbers"]["to_approve"] == 1
    report = ok(get(api, "hr/reports"))
    assert len(report["months"]) == 12 and report["active"] >= 2
