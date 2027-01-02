"""Existing academies get books and a chart of accounts. What HR posted until now moves to the
ledger of the same meaning, and what it approved but nobody paid waits in Accounts."""

from datetime import date
from decimal import Decimal

from django.db import migrations
from django.db.models import Min, Sum
from django.utils import timezone

from common.dates import financial_year
from ledger.setup import GROUPS, LEDGERS

PREFIX = {"payment": "PAY", "receipt": "REC", "journal": "JV"}


def label(year):
    return f"{year.first:%Y}-{year.last:%y}"


def chart(ledger, academy_id, starts_on):
    ledger("Books")._base_manager.create(academy_id=academy_id, starts_on=starts_on)
    groups = {}
    for n, (name, kind, _) in enumerate(GROUPS, start=1):
        groups[name] = ledger("Group")._base_manager.create(
            academy_id=academy_id, name=name, kind=kind, order=n
        )
    ledger("Ledger")._base_manager.bulk_create(
        ledger("Ledger")(
            academy_id=academy_id, code=c, name=n, group=groups[g], key=str(k), money=m
        )
        for c, n, g, k, m in LEDGERS
    )
    rows = ledger("Ledger")._base_manager.filter(academy_id=academy_id).exclude(key="")
    return {x.key: x.pk for x in rows}


def number(ledger, academy_id, keys):
    """Give each old entry its ledger, type, year and number, oldest first."""
    years = {}
    entries = ledger("JournalEntry")._base_manager.filter(academy_id=academy_id)
    for entry in entries.order_by("created_at", "id"):
        money = Decimal(0)
        for line in ledger("JournalLine")._base_manager.filter(entry=entry):
            line.ledger_id = keys[line.account]
            line.save(update_fields=["ledger"])
            if line.account in ("cash", "bank"):
                money += line.debit - line.credit
        entry.type = "journal" if not money or entry.reverses_id else (
            "receipt" if money > 0 else "payment"
        )  # fmt: skip
        first, last = financial_year(entry.date)
        if first not in years:
            years[first] = ledger("Year")._base_manager.create(
                academy_id=academy_id, first=first, last=last
            )
        year = years[first]
        entry.year = year
        entry.number = year.numbers[entry.type] = year.numbers.get(entry.type, 0) + 1
        entry.code = f"{PREFIX[entry.type]}/{label(year)}/{entry.number:04d}"
        entry.save()
    for year in years.values():
        year.save()


def ask(apps, kind, approval, source, *, payee, about, amount, employee, by):
    payout = apps.get_model("ledger", "Payout")._base_manager.create(
        academy_id=source.academy_id, kind=kind, source_id=source.public_id, payee=payee[:150],
        about=about[:300], amount=amount, asked_by_id=by,
    )  # fmt: skip
    found = apps.get_model("hr", "Approval")._base_manager.create(
        academy_id=source.academy_id, kind=approval, source_id=payout.public_id,
        employee_id=employee, size=amount, summary=f"₹{amount:,.2f} to {payee}. {about}"[:300],
    )  # fmt: skip
    apps.get_model("hr", "ApprovalTask")._base_manager.create(
        academy_id=source.academy_id, approval=found, order=1, label="Accounts",
        permission="payout.approve", status="waiting",
    )  # fmt: skip


def waiting(apps, academy_id):
    hr = lambda name: apps.get_model("hr", name)._base_manager.filter(  # noqa: E731
        academy_id=academy_id
    )

    def name_of(employee):
        member = employee.membership
        return member.user.full_name if member else employee.full_name

    for p in hr("Payroll").filter(status="approved"):
        slips = hr("Payslip").filter(payroll=p)
        sender = (
            hr("Employee").filter(membership__user_id=p.approved_by_id or 0).first()
            or hr("Employee").order_by("id").first()
        )
        n = slips.count()
        ask(
            apps, "salary", "pay_salary", p, payee=f"{n} employee{'s' if n != 1 else ''}",
            about=f"Salaries for {p.month:%B %Y}.", by=p.approved_by_id, employee=sender.pk,
            amount=slips.aggregate(v=Sum("net"))["v"] or Decimal(0),
        )  # fmt: skip
    people = ("employee__membership__user",)
    claims = hr("ExpenseClaim").filter(status="approved", with_salary=False, payslip=None)
    for c in claims.select_related(*people, "category"):
        ask(
            apps, "claim", "pay_claim", c, payee=name_of(c.employee),
            about=f"{c.category.name}: {c.about}.", amount=c.approved_amount or c.amount,
            employee=c.employee_id, by=c.decided_by_id,
        )  # fmt: skip
    for x in hr("Loan").filter(paid_on=None).select_related(*people):
        ask(
            apps, "loan", "pay_loan", x, payee=name_of(x.employee), amount=x.amount,
            about=f"Advance or loan, ₹{x.instalment:,.2f} back each month from "
            f"{x.starts_on:%B %Y}.", employee=x.employee_id, by=None,
        )  # fmt: skip


def forwards(apps, schema_editor):
    ledger = lambda name: apps.get_model("ledger", name)  # noqa: E731
    today = timezone.localdate()
    for academy_id in apps.get_model("tenants", "Academy").objects.values_list("pk", flat=True):
        entries = ledger("JournalEntry")._base_manager.filter(academy_id=academy_id)
        oldest = entries.aggregate(v=Min("date"))["v"] or today
        # Salaries are paid from October 2026, so the books must not begin after that.
        begins = min(oldest, today, date(2026, 10, 1) if today < date(2027, 4, 1) else today)
        keys = chart(ledger, academy_id, financial_year(begins)[0])
        number(ledger, academy_id, keys)
        waiting(apps, academy_id)


class Migration(migrations.Migration):
    dependencies = [
        ("ledger", "0003_accounts"),
        ("hr", "0005_accounts"),
        ("rbac", "0010_accounts_permissions"),
        ("tenants", "0008_academy_razorpay_key_id_academy_razorpay_key_secret_and_more"),
    ]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
