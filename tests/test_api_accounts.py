# ruff: noqa: F811 - fixtures shared with test_api_hr
"""The academy's own books: double entry, vouchers, years, and payments that HR asks for."""

import uuid
from datetime import date
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext

from common.exceptions import BusinessError
from common.models import AuditLog
from ledger import services
from ledger.models import JournalEntry, JournalLine, Payout, Voucher
from notifications.models import Notification
from tests.test_api_hr import (  # noqa: F401
    PAID,
    _today,
    add,
    decide,
    get,
    make_hr,
    media_files,
    named,
    ok,
    patch,
    pay,
    post,
    refused,
    send_money,
    spend,
    start,
    through_accounts,
    waiting,
)

A = "accounts"


def put(api, url, body):
    return api.put(f"/api/v1/{url}/", body, format="json")


def delete(api, url):
    return api.delete(f"/api/v1/{url}/")


def ledger(api, name):
    rows = ok(get(api, f"{A}/ledgers", search=name))["results"]
    return next(r["id"] for r in rows if r["name"] == name)


def body(api, debit="Rent", credit="Bank account", amount="1000", **extra):
    return {
        "type": "payment", "day": "2027-01-10", "note": "January rent",
        "lines": [
            {"ledger": ledger(api, debit), "debit": amount},
            {"ledger": ledger(api, credit), "credit": amount},
        ],
        **extra,
    }  # fmt: skip


def make(api, **extra):
    return ok(post(api, f"{A}/vouchers", body(api, **extra)), 201)


def posted(api, **extra):
    found = make(api, **extra)
    found = ok(post(api, f"{A}/vouchers/{found['id']}/submit"))
    ok(decide(api, found))
    return ok(get(api, f"{A}/vouchers/{found['id']}"))


def balance(api, name):
    rows = ok(get(api, f"{A}/ledgers", search=name))["results"]
    return next(Decimal(r["balance"]) for r in rows if r["name"] == name)


@pytest.fixture
def staff(api, make_hr, academy):
    client = make_hr(academy)
    pay(api, client.employee, 20000)
    return client


# --- double entry ---------------------------
def test_a_voucher_from_draft_to_posted(api, academy):
    draft = make(api, amount="1000.55")
    assert (draft["status"], draft["total"], draft["number"]) == ("draft", "1000.55", "")
    assert balance(api, "Rent") == 0  # nothing is in the books yet
    sent = ok(post(api, f"{A}/vouchers/{draft['id']}/submit"))
    assert (sent["status"], sent["approval"]["waiting_for"]) == ("waiting", "Accounts")
    assert balance(api, "Rent") == 0
    refused(patch(api, f"{A}/vouchers/{draft['id']}", {"note": "x"}), "waiting")
    ok(decide(api, sent))
    done = ok(get(api, f"{A}/vouchers/{draft['id']}"))
    assert (done["status"], done["number"]) == ("posted", "PAY/2026-27/0001")
    assert balance(api, "Rent") == Decimal("1000.55")
    assert balance(api, "Bank account") == Decimal("-1000.55")
    refused(patch(api, f"{A}/vouchers/{draft['id']}", {"note": "x"}), "posted")
    refused(post(api, f"{A}/vouchers/{draft['id']}/cancel", {"note": "x"}), "posted")
    refused(decide(api, sent), "posted")  # a second click
    assert JournalEntry.objects.all_tenants().count() == 1


def test_what_a_voucher_needs(api):
    url = f"{A}/vouchers"
    wrong = body(api)
    wrong["lines"][1]["credit"] = "999.99"
    bad = ok(post(api, url, wrong), 201)  # a draft may be unfinished
    refused(post(api, f"{url}/{bad['id']}/submit"), "must be equal")
    for line in ({}, {"debit": "0"}, {"debit": "-1"}, {"debit": "1", "credit": "1"},
                 {"debit": "1.005"}):  # fmt: skip
        one = {**body(api), "lines": [{"ledger": ledger(api, "Rent"), **line}]}
        assert post(api, url, one).status_code == 400, line
    nobody = {**body(api), "lines": [{"ledger": str(uuid.uuid4()), "debit": "1"}]}
    assert post(api, url, nobody).status_code == 400
    for extra, words in (
        ({"type": "journal"}, "need a payment"),
        ({"type": "receipt"}, "debit side"),
        ({"type": "contra"}, "between cash and bank"),
        ({"day": "2027-02-01"}, "not come"),
        ({"day": "2025-02-01"}, "books begin"),
    ):
        found = make(api, **extra)
        refused(post(api, f"{url}/{found['id']}/submit"), words)
    made = posted(api, debit="Cash in hand", type="contra")
    assert made["number"] == "CON/2026-27/0001"


def test_only_balanced_entries_can_be_written(api, academy, tenant):
    at = {"day": date(2027, 1, 5), "source": "x", "note": "x", "actor": None}
    with tenant(academy):
        for lines in (
            [("bank", Decimal(10)), ("cash", Decimal(-9))],
            [("bank", Decimal("1.005")), ("cash", Decimal("-1.005"))],
        ):
            with pytest.raises(BusinessError):
                services.post(academy, source_id=uuid.uuid4(), lines=lines, **at)
        one = uuid.uuid4()
        lines = [("bank", Decimal(10)), ("cash", Decimal(-10))]
        first = services.post(academy, source_id=one, lines=lines, **at)
        assert services.post(academy, source_id=one, lines=lines, **at) == first
        assert JournalLine.objects.count() == 2


def test_sending_twice_makes_one_voucher(api):
    once = str(uuid.uuid4())
    sent = body(api, once=once)
    a, b = (ok(post(api, f"{A}/vouchers", sent), 201) for _ in range(2))
    assert a["id"] == b["id"] and ok(get(api, f"{A}/vouchers"))["count"] == 1


def test_numbers_follow_each_other_by_kind_and_year(api):
    ok(patch(api, f"{A}/settings", {"starts_on": "2025-04-01", "prefixes": {"payment": "P"}}))
    numbers = [posted(api)["number"], posted(api)["number"]]
    numbers.append(posted(api, debit="Bank account", credit="Donations", type="receipt")["number"])
    numbers.append(posted(api, day="2026-01-10")["number"])
    assert numbers == ["P/2026-27/0001", "P/2026-27/0002", "REC/2026-27/0001", "P/2025-26/0001"]
    assert patch(api, f"{A}/settings", {"prefixes": {"payment": "JV"}}).status_code == 400
    refused(patch(api, f"{A}/settings", {"starts_on": "2026-04-01"}), "posted already")


def test_reversing_and_correcting(api):
    done = posted(api)
    url = f"{A}/vouchers/{done['id']}"
    refused(post(api, f"{url}/correct"), "Reverse it first")
    assert post(api, f"{url}/reverse").status_code == 400  # say why
    assert ok(post(api, f"{url}/reverse", {"note": "Wrong month"}))["status"] == "reversed"
    refused(post(api, f"{url}/reverse", {"note": "x"}), "reversed")
    assert balance(api, "Rent") == 0
    new = ok(post(api, f"{url}/correct"), 201)
    assert (new["status"], new["corrects"], len(new["lines"])) == ("draft", done["id"], 2)
    rows = ok(get(api, f"{A}/entries"))["results"]  # the newest first
    assert rows[0]["reverses"] == done["number"] and rows[1]["reversed_by"] == rows[0]["code"]


def test_sent_back_changed_and_sent_again(api, make_hr, academy):
    clerk = make_hr(academy, "voucher.create")
    found = make(clerk)
    sent = ok(post(clerk, f"{A}/vouchers/{found['id']}/submit"))
    assert Notification.objects.all_tenants().filter(recipient=api.member).exists()
    about = ok(get(api, f"my-hr/approvals/{sent['approval']['id']}"))
    assert len(about["voucher"]["lines"]) == 2
    assert decide(api, sent, "decline").status_code == 400
    ok(decide(api, sent, "decline", "Attach the bill"))
    told = Notification.objects.all_tenants().filter(recipient=clerk.member)
    assert told.filter(title="Voucher sent back").exists()
    found = ok(patch(clerk, f"{A}/vouchers/{found['id']}", {"note": "Rent, with the bill"}))
    assert (found["status"], found["decision_note"]) == ("returned", "Attach the bill")
    sent = ok(post(clerk, f"{A}/vouchers/{found['id']}/submit"))
    assert decide(clerk, sent).status_code in (404, 409)  # not one's own
    ok(decide(api, sent))
    assert told.filter(title="Voucher posted").exists()


# --- who may do what ---------------------------
def test_permissions(api, make_hr, academy, client, media_files):
    clerk, other = make_hr(academy, "voucher.create"), make_hr(academy, "voucher.create")
    nobody, reader = make_hr(academy), make_hr(academy, "books.view")
    mine = make(clerk)
    file = SimpleUploadedFile("bill.pdf", b"%PDF-1.4 x")
    r = clerk.post(f"/api/v1/{A}/vouchers/{mine['id']}/files/", {"file": file})
    [attached] = ok(r, 201)["files"]
    assert client.get(attached["link"]).status_code == 200
    assert get(other, f"{A}/vouchers/{mine['id']}").status_code == 404
    assert ok(get(other, f"{A}/vouchers"))["count"] == 0
    assert ok(get(reader, f"{A}/vouchers"))["count"] == 1
    assert ok(get(clerk, f"{A}/ledgers"))["results"][0]["balance"] is None  # names only
    for url in (
        "dashboard", "settings", "ledgers", "vouchers", "payouts", "entries", "audit",
        "reports/trial-balance", "years", "groups", "openings", "approval-rules",
    ):  # fmt: skip
        assert get(nobody, f"{A}/{url}").status_code == 403, url
    for url in ("entries", "payouts", "audit", "reports/balance-sheet"):
        assert get(clerk, f"{A}/{url}").status_code == 403, url
    assert post(reader, f"{A}/vouchers", body(api)).status_code == 403
    assert post(reader, f"{A}/lock", {"until": "2026-12-31"}).status_code == 403
    assert get(reader, f"{A}/reports/trial-balance", file=1).status_code == 403
    assert "payouts" not in ok(get(clerk, f"{A}/dashboard"))
    assert "bank" not in ok(get(clerk, f"{A}/dashboard"))


def test_another_academy_sees_nothing(api, make_academy, api_for, make_hr, academy, staff, client,
                                      media_files):  # fmt: skip
    ok(post(api, f"hr/expenses/{ok(spend(staff, api), 201)['id']}/approve"))
    paying = waiting(api, "claim")
    done = posted(api)
    other = api_for(make_academy(2))
    theirs = ledger(api, "Rent")
    for url in (f"vouchers/{done['id']}", f"payouts/{paying['id']}", f"ledgers/{theirs}/statement"):
        assert get(other, f"{A}/{url}").status_code == 404, url
    for url in ("vouchers", "payouts", "entries", "audit"):
        assert ok(get(other, f"{A}/{url}"))["count"] == 0, url
    assert ok(get(other, f"{A}/entries", ledger=theirs))["count"] == 0
    for url in (f"vouchers/{done['id']}/reverse", f"payouts/{paying['id']}/let-go"):
        assert post(other, f"{A}/{url}", {"note": "x"}).status_code == 404, url
    for url in ("again", "take-back"):
        assert post(other, f"{A}/payouts/{paying['id']}/{url}").status_code == 404
    assert decide(other, paying).status_code == 404
    assert delete(other, f"{A}/ledgers/{theirs}").status_code == 404
    assert post(other, f"{A}/vouchers", body(api)).status_code == 400  # ledgers of the first
    wrong = {"lines": [{"ledger": theirs, "debit": "5"}]}
    assert put(other, f"{A}/openings", wrong).status_code == 400
    group = {"group": ok(get(api, f"{A}/groups"))["results"][0]["id"]}
    assert patch(other, f"{A}/ledgers/{ledger(other, 'Rent')}", group).status_code == 400
    assert ok(get(other, f"{A}/reports/trial-balance"))["rows"] == []
    assert float(ok(get(other, f"{A}/dashboard"))["bank"]) == 0
    # Paying one's own from a ledger of the other academy.
    ok(decide(api, paying))
    bank = ledger(other, "Bank account")
    r = post(api, f"{A}/payouts/{paying['id']}/pay", {**PAID, "ledger": bank})
    assert r.status_code == 400


def test_nobody_approves_their_own(api, make_hr, academy):
    refused(patch(api, f"{A}/settings", {"two_people": True}), "At least two")
    second = make_hr(academy, "voucher.create", "voucher.approve", "payout.approve")
    ok(patch(api, f"{A}/settings", {"two_people": True}))
    sent = ok(post(second, f"{A}/vouchers/{make(second)['id']}/submit"))
    refused(decide(second, sent), "someone else")
    assert Voucher.objects.all_tenants().get().status == "waiting"
    ok(decide(api, sent))


def test_steps_by_role_and_amount(api, make_hr, academy, staff):
    boss = make_hr(academy, "payout.view")
    steps = [{"who": "role", "role": str(boss.member.role.public_id)},
             {"who": "role", "role": str(api.member.role.public_id), "above": "1000"}]  # fmt: skip
    ok(put(api, f"{A}/approval-rules", {"kind": "pay_claim", "steps": steps}))
    assert put(api, f"{A}/approval-rules", {"kind": "leave", "steps": []}).status_code == 400
    assert put(api, "hr/approval-rules", {"kind": "pay_claim", "steps": []}).status_code == 400
    assert {r["kind"] for r in ok(get(api, "hr/approval-rules"))} & {
        "voucher",
        "pay_claim",
    } == set()
    claim = ok(spend(staff, api, "1500"), 201)["id"]
    ok(post(api, f"hr/expenses/{claim}/approve"))
    item = waiting(api, "claim")
    assert len(item["approval"]["steps"]) == 2
    ok(decide(boss, item))
    assert waiting(api, "claim")["id"] == item["id"]  # one more step
    refused(send_money(api, item), "not approved")
    ok(decide(api, item))
    ok(send_money(api, item))


# --- HR ---------------------------
def test_salaries_need_accounts(api, staff, make_hr, academy):
    run = start(api)["id"]
    ok(post(api, f"hr/payroll/{run}/approve"))
    shown = ok(get(api, f"hr/payroll/{run}"))
    assert (shown["status"], shown["payout"]["status"]) == ("approved", "waiting")
    item = waiting(api, "salary")
    refused(send_money(api, item), "not approved")
    ok(decide(api, item, "decline", "Wait for the fees"))
    shown = ok(get(api, f"hr/payroll/{run}"))["payout"]
    assert (shown["status"], shown["note"]) == ("declined", "Wait for the fees")
    assert shown["can_ask_again"]
    outsider = make_hr(academy, "expense.decide")
    assert post(outsider, f"{A}/payouts/{item['id']}/again").status_code == 403
    ok_again = post(api, f"{A}/payouts/{item['id']}/again")
    assert ok_again.status_code == 204
    refused(post(api, f"{A}/payouts/{item['id']}/again"), "last declined")
    refused(post(api, f"hr/payroll/{run}/approve"))  # no second posting either
    clerk = make_hr(academy, "payout.view", "payout.pay")
    item = waiting(api, "salary")
    assert decide(clerk, item).status_code == 404  # may pay, but not approve
    ok(decide(api, item))
    assert (
        Notification.objects.all_tenants()
        .filter(recipient=clerk.member, title__startswith="To pay")
        .exists()
    )
    assert balance(api, "Salaries to pay") == -20000
    wrong = {**PAID, "method": "cash", "ledger": ledger(api, "Bank account")}
    refused(post(api, f"{A}/payouts/{item['id']}/pay", wrong), "does not fit")
    paid = ok(send_money(clerk, item))
    assert (paid["status"], paid["paid_from"]) == ("paid", "Bank account")
    assert balance(api, "Salaries to pay") == 0 and balance(api, "Bank account") == -20000
    assert ok(get(api, f"hr/payroll/{run}"))["status"] == "paid"
    refused(send_money(clerk, item), "")
    assert JournalEntry.objects.all_tenants().count() == 2


def test_taking_back_what_hr_sent(api, staff):
    run = start(api)["id"]
    ok(post(api, f"hr/payroll/{run}/approve"))
    item = waiting(api, "salary")
    ok(post(api, f"hr/payroll/{run}/reopen", {"note": "Wrong"}))
    assert ok(get(api, f"{A}/payouts/{item['id']}"))["status"] == "cancelled"
    assert decide(api, item).status_code == 409
    assert balance(api, "Salaries") == 0
    ok(post(api, f"hr/payroll/{run}/approve"))
    item = waiting(api, "salary")
    ok(decide(api, item))
    refused(post(api, f"hr/payroll/{run}/reopen", {"note": "x"}), "Accounts has approved")
    ok(post(api, f"{A}/payouts/{item['id']}/let-go", {"note": "Not enough in the bank"}))
    ok(post(api, f"hr/payroll/{run}/reopen", {"note": "x"}))
    refused(post(api, f"{A}/payouts/{item['id']}/again"), "changed meanwhile")


def test_a_claim_tells_both_sides(api, staff, academy):
    claim = ok(spend(staff, api), 201)["id"]
    ok(post(api, f"hr/expenses/{claim}/approve"))
    through_accounts(api, "claim")
    titles = list(
        Notification.objects.all_tenants().filter(recipient=staff.member)
        .order_by("id").values_list("title", flat=True)
    )  # fmt: skip
    assert "Expense claim: Accounts approved the payment" in titles
    assert titles[-1] == "Expense claim paid"
    [row] = ok(get(staff, "my-hr/expenses"))["results"]
    assert row["payout"]["status"] == "paid" and not row["payout"]["can_ask_again"]


# --- ledgers and groups ---------------------------
def test_the_chart(api):
    groups = {g["name"]: g for g in ok(get(api, f"{A}/groups"))["results"]}
    costs, cash = groups["Running costs"]["id"], groups["Cash and bank"]["id"]
    new = ok(post(api, f"{A}/ledgers", {"code": "5200", "name": "Garden", "group": costs}), 201)
    assert (
        post(api, f"{A}/ledgers", {"code": "5200", "name": "X", "group": costs}).status_code == 409
    )
    one = f"{A}/ledgers/{new['id']}"
    refused(patch(api, one, {"money": "bank"}), "group of assets")
    posted(api, debit="Garden")
    refused(patch(api, one, {"group": cash}), "is fixed")
    refused(patch(api, one, {"is_active": False}), "has a balance")
    refused(delete(api, one), "Turn it off")
    assert ok(patch(api, one, {"name": "Garden care"}))["name"] == "Garden care"
    salaries = ledger(api, "Salaries")
    refused(delete(api, f"{A}/ledgers/{salaries}"), "itself uses")
    refused(patch(api, f"{A}/ledgers/{salaries}", {"is_active": False}), "itself uses")
    assert ok(patch(api, f"{A}/ledgers/{salaries}", {"name": "Pay"}))["name"] == "Pay"
    refused(delete(api, f"{A}/groups/{costs}"), "not empty")
    inner = {"name": "Garden costs", "kind": "expense", "parent": costs}
    inner = ok(post(api, f"{A}/groups", inner), 201)["id"]
    refused(post(api, f"{A}/groups", {"name": "x", "kind": "expense", "parent": inner}), "deeper")
    refused(post(api, f"{A}/groups", {"name": "x", "kind": "asset", "parent": costs}), "same kind")
    assert delete(api, f"{A}/groups/{inner}").status_code == 204
    spare = ok(post(api, f"{A}/ledgers", {"code": "5201", "name": "Spare", "group": costs}), 201)
    make(api, debit="Spare")
    refused(delete(api, f"{A}/ledgers/{spare['id']}"), "voucher uses")


def test_opening_balances(api):
    bank, capital = ledger(api, "Bank account"), ledger(api, "Capital")
    lines = [{"ledger": bank, "debit": "50000"}, {"ledger": capital, "credit": "40000"}]
    found = ok(put(api, f"{A}/openings", {"lines": lines}))
    by_name = {x["name"]: Decimal(x["amount"]) for x in found["lines"]}
    assert by_name["Opening balance difference"] == -10000
    assert float(ok(get(api, f"{A}/dashboard"))["opening_gap"]) == -10000
    lines[1]["credit"] = "50000"
    ok(put(api, f"{A}/openings", {"lines": lines}))
    ok(put(api, f"{A}/openings", {"lines": lines}))  # the same again writes nothing
    assert JournalEntry.objects.all_tenants().count() == 3
    assert balance(api, "Opening balance difference") == 0
    wrong = [{"ledger": ledger(api, "Rent"), "debit": "1"}]
    refused(put(api, f"{A}/openings", {"lines": wrong}), "begin each year")


# --- locks and years ---------------------------
def test_locked_days(api):
    assert ok(post(api, f"{A}/lock", {"until": "2026-12-31"}))["locked_until"] == "2026-12-31"
    late = make(api, day="2026-12-31")
    refused(post(api, f"{A}/vouchers/{late['id']}/submit"), "locked until")
    ok(patch(api, f"{A}/vouchers/{late['id']}", {"day": "2027-01-01"}))
    ok(post(api, f"{A}/vouchers/{late['id']}/submit"))
    refused(post(api, f"{A}/lock", {"until": "2026-11-30"}), "Say why")
    ok(post(api, f"{A}/lock", {"until": None, "note": "A late bill"}))
    refused(post(api, f"{A}/lock", {"until": "2027-01-21"}), "over")
    assert AuditLog.objects.filter(action="books.locked").count() == 2


def test_closing_and_reopening_a_year(api):
    ok(patch(api, f"{A}/settings", {"starts_on": "2025-04-01"}))
    posted(api, debit="Bank account", credit="Donations", type="receipt", day="2026-02-01",
           amount="5000")  # fmt: skip
    posted(api, day="2026-02-02")
    posted(api, amount="300")  # the year after
    years = {y["label"]: y["id"] for y in ok(get(api, f"{A}/years"))["results"]}
    refused(post(api, f"{A}/years/{years['2026-27']}/close"), "not over")
    ok(post(api, f"{A}/lock", {"until": "2026-03-31"}))  # which does not stop the closing
    unsent = make(api, day="2026-03-01")
    refused(post(api, f"{A}/years/{years['2025-26']}/close"), "not posted yet")
    ok(post(api, f"{A}/vouchers/{unsent['id']}/cancel", {"note": "Twice"}))
    ok(post(api, f"{A}/years/{years['2025-26']}/close"))
    assert balance(api, "Retained earnings") == -4000
    assert balance(api, "Rent") == 300
    late = make(api, day="2026-03-30")
    refused(post(api, f"{A}/vouchers/{late['id']}/submit"), "is closed")
    old = {"from": "2025-04-01", "to": "2026-03-31"}
    found = ok(get(api, f"{A}/reports/profit-and-loss", **old))
    assert float(found["surplus"]) == 4000  # the closing entry does not empty the report
    sheet = ok(get(api, f"{A}/reports/balance-sheet"))
    assert float(sheet["difference"]) == 0 and float(sheet["result"]) == -300
    now = ok(get(api, f"{A}/reports/trial-balance"))["totals"]
    assert now["closing_debit"] == now["closing_credit"]
    assert post(api, f"{A}/years/{years['2025-26']}/reopen").status_code == 400
    ok(post(api, f"{A}/years/{years['2025-26']}/reopen", {"note": "A bill came late"}))
    assert balance(api, "Retained earnings") == 0 and balance(api, "Rent") == 1300
    now = ok(get(api, f"{A}/reports/trial-balance"))
    assert any("not closed yet" in r["name"] for r in now["rows"])
    assert now["totals"]["closing_debit"] == now["totals"]["closing_credit"]


# --- reports ---------------------------
def test_reports_agree(api, staff):
    lines = [{"ledger": ledger(api, "Bank account"), "debit": "100000"},
             {"ledger": ledger(api, "Capital"), "credit": "100000"}]  # fmt: skip
    ok(put(api, f"{A}/openings", {"lines": lines}))
    ok(post(api, f"hr/payroll/{start(api)['id']}/approve"))
    through_accounts(api, "salary")
    posted(api, debit="Bank account", credit="Tuition fees", type="receipt", amount="35000")
    posted(api, amount="1000.10")
    trial = ok(get(api, f"{A}/reports/trial-balance"))["totals"]
    for side in ("", "opening_", "closing_"):
        assert trial[f"{side}debit"] == trial[f"{side}credit"]
    result = ok(get(api, f"{A}/reports/profit-and-loss"))
    assert float(result["surplus"]) == 35000 - 20000 - 1000.10
    sheet = ok(get(api, f"{A}/reports/balance-sheet"))
    assert float(sheet["difference"]) == 0
    assert float(sheet["assets"]) == 100000 + float(result["surplus"])
    bank = ok(get(api, f"{A}/ledgers/{ledger(api, 'Bank account')}/statement",
                  **{"from": "2027-01-05"}))  # fmt: skip
    assert float(bank["before"]) == 100000
    assert [float(r["balance"]) for r in bank["results"]] == [80000, 115000, 113999.90]
    assert bank["after"] == "113999.90"  # as text, to the cent
    assert Decimal(bank["after"]) == balance(api, "Bank account")
    second = ok(
        get(api, f"{A}/ledgers/{ledger(api, 'Bank account')}/statement", page_size=2, page=2)
    )
    assert float(second["results"][-1]["balance"]) == 113999.90  # also on a later page
    home = ok(get(api, f"{A}/dashboard"))
    assert float(home["bank"]) == 113999.90 and len(home["months"]) == 12
    assert ok(get(api, f"{A}/entries", type="receipt"))["count"] == 1
    assert (
        ok(get(api, f"{A}/entries", ledger=ledger(api, "Rent")))["results"][0]["total"] == "1000.10"
    )


def test_files_and_audit(api):
    posted(api, note="=HYPERLINK(1)")
    for url, words in {
        "entries": "'=HYPERLINK(1)", "reports/trial-balance": "Rent",
        "reports/profit-and-loss": "1000.00", "reports/balance-sheet": "Bank account",
        f"ledgers/{ledger(api, 'Rent')}/statement": "PAY/2026-27/0001",
    }.items():  # fmt: skip
        assert words in ok(get(api, f"{A}/{url}", file=1))["text"], url
    assert get(api, f"{A}/entries", **{"from": "2027-01-10", "to": "2027-01-01"}).status_code == 400
    AuditLog.objects.update(created_at="2027-01-19T00:00:00Z")
    rows = ok(get(api, f"{A}/audit"))["results"]
    assert {"voucher.created", "voucher.sent", "voucher.posted", "books.downloaded"} <= {
        r["action"] for r in rows
    }
    assert rows[0]["by"]
    assert api.delete(f"/api/v1/{A}/audit/{rows[0]['id']}/").status_code == 404


def test_lists_take_the_same_number_of_queries(api, make_hr, academy):
    def count(url):
        with CaptureQueriesContext(connection) as found:
            ok(get(api, f"{A}/{url}"))
        return len(found)

    lists = ("vouchers", "entries", "payouts", "ledgers", "dashboard", "reports/trial-balance")

    def more():
        posted(api)
        client = make_hr(academy)
        ok(post(api, f"hr/expenses/{ok(spend(client, api), 201)['id']}/approve"))

    more()
    for url in lists:
        count(url)
    before = {url: count(url) for url in lists}
    more()
    more()
    assert {url: count(url) for url in lists} == before
    assert max(before.values()) <= 25
    assert Payout.objects.all_tenants().count() == 3


def test_a_changed_voucher_line_must_be_complete(api):
    found = make(api)
    half = [{"ledger": ledger(api, "Rent")}]
    assert patch(api, f"{A}/vouchers/{found['id']}", {"lines": half}).status_code == 400
