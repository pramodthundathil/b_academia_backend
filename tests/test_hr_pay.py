"""The sums of PF, ESI and gratuity, against published examples."""

from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as Obj

import pytest

from hr import pay
from hr.models import HrSettings

RULES = HrSettings(pf_on=True, esi_on=True)


def person(**kwargs):
    return Obj(
        **{
            "pf_member": True, "pf_on_full_wage": False, "eps_member": True, "uan": "1" * 12,
            "esi_member": False, "date_of_birth": None, "bank_account": "123456789",
            "joined_on": date(2020, 1, 1), "left_on": None, "type": "permanent",
            "exit_reason": "", **kwargs,
        }
    )  # fmt: skip


def parts(basic, hra=0, tax=0):
    made = [
        (Obj(kind="earning", name="Basic", is_wage=True, goes_to=""), D(basic)),
        (Obj(kind="earning", name="HRA", is_wage=False, goes_to=""), D(hra)),
        (Obj(kind="deduction", name="TDS", is_wage=False, goes_to="tds"), D(tax)),
    ]
    return [p for p in made if p[1]]


@pytest.mark.parametrize(
    "wages, employee, eps, employer, edli",
    [
        (25000, 3000, 2083, 917, 125),  # the most, since 17 September 2026
        (20000, 2400, 1666, 734, 100),
        (60000, 3000, 2083, 917, 125),  # nothing above the limit
    ],
)
def test_provident_fund(wages, employee, eps, employer, edli):
    found = pay.provident_fund(D(wages), RULES, full_wage=False, pension=True)
    assert (found.employee, found.eps, found.employer, found.edli) == (
        employee,
        eps,
        employer,
        edli,
    )


def test_provident_fund_on_the_full_wage_and_without_pension():
    found = pay.provident_fund(D(60000), RULES, full_wage=True, pension=True)
    assert (found.employee, found.eps, found.employer) == (7200, 2083, 5117)
    found = pay.provident_fund(D(20000), RULES, full_wage=False, pension=False)
    assert (found.eps, found.employer) == (0, 2400)


def test_no_pension_from_58_on():
    for born, eps in ((date(1968, 12, 2), 1666), (date(1968, 12, 1), 0)):
        found = pay.work_out(
            person(date_of_birth=born), parts(20000), month=date(2026, 12, 1),
            paid_days=D(31), rules=RULES,
        )  # fmt: skip
        assert found.pf.eps == eps


@pytest.mark.parametrize(
    "basic, others, wages",
    [(40000, 60000, 50000), (10000, 8000, 10000), (12000, 18000, 15000)],
)
def test_allowances_above_half_count_as_wages(basic, others, wages):
    assert pay.wage_base(D(basic), D(basic + others), D(50)) == wages


def test_esi_is_rounded_up_and_free_for_the_lowest_paid():
    assert pay.insurance(D(15000), D(30), RULES) == (113, 488)
    assert pay.insurance(D(5280), D(30), RULES) == (0, 172)  # 176 a day
    assert pay.insurance(D(0), D(0), RULES) == (0, 0)


def test_unpaid_days_lower_the_earnings_but_not_the_tax():
    found = pay.work_out(
        person(pf_member=False), parts(31000, 15500, 500), month=date(2026, 12, 1),
        paid_days=D("28.5"), rules=RULES,
    )  # fmt: skip
    assert [(n, a) for _, n, a, _ in found.lines] == [
        ("Basic", 28500),
        ("HRA", 14250),
        ("TDS", 500),
    ]
    assert found.wages == 28500


def test_warnings():
    found = pay.work_out(
        person(esi_member=True, uan="", bank_account=""), parts(24000), month=date(2026, 12, 1),
        paid_days=D(31), rules=RULES,
    )  # fmt: skip
    text = " ".join(found.warnings)
    assert "31 Mar 2027" in text and "UAN" in text and "bank account" in text


@pytest.mark.parametrize(
    "joined, left, years, due",
    [
        (date(2016, 1, 1), date(2026, 7, 31), 11, True),  # 10 years 7 months
        (date(2016, 1, 1), date(2026, 6, 30), 10, True),  # exactly six months more
        (date(2016, 1, 1), date(2026, 7, 1), 11, True),
        (date(2022, 1, 1), date(2026, 12, 31), 5, True),  # the last day is worked too
        (date(2022, 1, 1), date(2026, 12, 30), 5, False),
    ],
)
def test_gratuity(joined, left, years, due):
    who = person(joined_on=joined, left_on=left)
    found = pay.gratuity(who, D(26000), on=date(2027, 1, 2), rules=RULES)
    assert (found.years, found.is_due, found.amount) == (years, due, 15000 * years)


def test_gratuity_of_a_fixed_term_is_by_the_exact_time():
    who = person(type="fixed_term", joined_on=date(2025, 1, 1), left_on=date(2026, 7, 1))
    found = pay.gratuity(who, D(26000), on=date(2027, 1, 2), rules=RULES)
    assert found.is_due and found.years == D("1.50")
    who.left_on = date(2025, 11, 30)
    found = pay.gratuity(who, D(26000), on=date(2027, 1, 2), rules=RULES)
    assert not found.is_due and found.due_from == date(2026, 1, 1)


def test_gratuity_has_a_limit_and_needs_no_years_after_a_death():
    who = person(joined_on=date(1990, 1, 1))
    assert pay.gratuity(who, D(200000), on=date(2027, 1, 2), rules=RULES).amount == 2000000
    who = person(joined_on=date(2025, 1, 1), left_on=date(2026, 12, 31), exit_reason="death")
    assert pay.gratuity(who, D(26000), on=date(2027, 1, 2), rules=RULES).is_due
