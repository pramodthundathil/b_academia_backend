"""Existing academies get the lists, letters and questions that new ones get, and requests that
already wait can be decided in the new way."""

from django.db import migrations

# A copy, so that later changes of `hr.setup` do not change what this did.
TASKS = {
    "joining": [
        "Collect ID, PAN and certificates", "Sign the offer letter or contract",
        "Enter bank, PF and ESI details", "Set the salary", "Give ID card and equipment",
        "Introduce to the team",
    ],
    "leaving": [
        "Hand over classes and work", "Take back ID card and equipment",
        "Pay the final settlement", "Give experience and relieving letters", "Close the sign-in",
    ],
}  # fmt: skip
CRITERIA = [  # name, whom
    ("Knowledge of the subject", "trainer"), ("Teaching and clarity", "trainer"),
    ("Students' progress", "trainer"), ("Quality of work", "staff"), ("Getting work done", "staff"),
    ("Punctuality", ""), ("Working with others", ""),
]  # fmt: skip
LETTERS = {
    "Offer letter": "<p>Dear {name},</p><p>We are pleased to offer you the position of "
    "{job_title} at {academy}, from {joined_on}. Your monthly gross salary will be {salary}.</p>"
    "<p>Please sign a copy of this letter to accept.</p>",
    "Confirmation letter": "<p>Dear {name},</p><p>You have completed your probation. We confirm "
    "you as {job_title} at {academy}, from {confirmed_on}.</p>",
    "Experience letter": "<p>To whom it may concern,</p><p>{name} (employee number {code}) worked "
    "at {academy} as {job_title} from {joined_on} to {left_on}.</p><p>We wish them well.</p>",
    "Relieving letter": "<p>Dear {name},</p><p>We accept your resignation. You are relieved of "
    "your duties as {job_title} at {academy} at the end of {left_on}.</p>",
    "Salary certificate": "<p>To whom it may concern,</p><p>{name} works at {academy} as "
    "{job_title} since {joined_on}. Their monthly gross salary is {salary}.</p>",
}

WAITING = [("LeaveRequest", "leave", "staff_leave.decide"),
           ("ExpenseClaim", "expense", "expense.decide")]  # fmt: skip


def forwards(apps, schema_editor):
    hr = lambda name: apps.get_model("hr", name)  # noqa: E731
    Criterion = apps.get_model("talent", "Criterion")
    done = set(hr("TaskTemplate")._base_manager.values_list("academy_id", flat=True))
    have = hr("HrSettings")._base_manager.exclude(academy__in=done)
    for academy_id in have.values_list("academy_id", flat=True):
        hr("TaskTemplate")._base_manager.bulk_create(
            hr("TaskTemplate")(academy_id=academy_id, when=when, name=name, order=n)
            for when, names in TASKS.items()
            for n, name in enumerate(names, start=1)
        )
        hr("LetterTemplate")._base_manager.bulk_create(
            hr("LetterTemplate")(academy_id=academy_id, name=n, body=b) for n, b in LETTERS.items()
        )
        Criterion._base_manager.bulk_create(
            Criterion(academy_id=academy_id, name=n, whom=w) for n, w in CRITERIA
        )
    for model, kind, permission in WAITING:
        rows = hr(model)._base_manager.filter(status="requested")
        for r in rows.select_related("type" if kind == "leave" else "category"):
            if kind == "leave":
                text, size = f"{r.type.name}, {r.first:%-d %b} to {r.last:%-d %b %Y}", r.days
            else:
                text, size = f"{r.category.name}, {r.amount:,.2f}: {r.about}", r.amount
            approval = hr("Approval")._base_manager.create(
                academy_id=r.academy_id, kind=kind, source_id=r.public_id, size=size,
                employee_id=r.employee_id, summary=text[:300],
            )  # fmt: skip
            hr("ApprovalTask")._base_manager.create(
                academy_id=r.academy_id, approval=approval, order=1, label="HR",
                permission=permission, status="waiting",
            )  # fmt: skip


class Migration(migrations.Migration):
    dependencies = [
        ("hr", "0003_hr_more"),
        ("talent", "0001_hr_more"),
        ("rbac", "0009_more_hr_permissions"),
    ]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
