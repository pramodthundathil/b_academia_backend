"""What a new academy starts with. It can change all of it."""

from hr.models import (
    ExpenseCategory,
    HrSettings,
    LeaveType,
    LetterTemplate,
    PayComponent,
    TaskTemplate,
)
from talent.models import Criterion

COMPONENTS = [  # name, kind, is_wage, goes_to
    ("Basic", "earning", True, ""),
    ("Dearness allowance (DA)", "earning", True, ""),
    ("House rent allowance (HRA)", "earning", False, ""),
    ("Special allowance", "earning", False, ""),
    ("Professional tax", "deduction", False, "pt"),
    ("Income tax (TDS)", "deduction", False, "tds"),
]
LEAVE = [("Casual leave", True, 12), ("Sick leave", True, 12), ("Unpaid leave", False, 0)]
EXPENSES = ["Travel", "Food", "Stationery", "Phone and internet", "Other"]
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


def set_up_more(academy) -> None:
    """Lists for joining and leaving, letters, and what reviews ask."""
    TaskTemplate.objects.bulk_create(
        TaskTemplate(academy=academy, when=when, name=name, order=n)
        for when, names in TASKS.items()
        for n, name in enumerate(names, start=1)
    )
    LetterTemplate.objects.bulk_create(
        LetterTemplate(academy=academy, name=n, body=b) for n, b in LETTERS.items()
    )
    Criterion.objects.bulk_create(Criterion(academy=academy, name=n, whom=w) for n, w in CRITERIA)


def set_up(academy) -> None:
    set_up_more(academy)
    HrSettings.objects.create(academy=academy)
    PayComponent.objects.bulk_create(
        PayComponent(academy=academy, name=n, kind=k, is_wage=w, goes_to=g, order=i)
        for i, (n, k, w, g) in enumerate(COMPONENTS, start=1)
    )
    LeaveType.objects.bulk_create(
        LeaveType(academy=academy, name=n, is_paid=p, days_a_year=d) for n, p, d in LEAVE
    )
    ExpenseCategory.objects.bulk_create(ExpenseCategory(academy=academy, name=n) for n in EXPENSES)
