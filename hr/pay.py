"""The sums of a payslip and of gratuity. Nothing here reads or writes the database."""

import calendar
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

from common.dates import add_months

ZERO = Decimal(0)
PAISA, RUPEE = Decimal("0.01"), Decimal(1)
PENSION_AGE = 58  # from then on nothing goes to the pension scheme


def paise(value: Decimal) -> Decimal:
    return value.quantize(PAISA, ROUND_HALF_UP)


def rupees(value: Decimal) -> Decimal:
    return value.quantize(RUPEE, ROUND_HALF_UP)


def next_rupee(value: Decimal) -> Decimal:
    return value.quantize(RUPEE, ROUND_CEILING)


def month_end(month: date) -> date:
    return month.replace(day=calendar.monthrange(month.year, month.month)[1])


def whole_years(start: date, end: date) -> int:
    """Birthdays, or years of service, completed by `end`."""
    return end.year - start.year - ((end.month, end.day) < (start.month, start.day))


def wage_base(wages: Decimal, earnings: Decimal, floor_percent: Decimal) -> Decimal:
    """Basic and DA, or half of all earnings when allowances are more than that."""
    return max(wages, earnings * floor_percent / 100)


@dataclass
class Provident:
    wages: Decimal = ZERO
    employee: Decimal = ZERO
    employer: Decimal = ZERO
    eps_wages: Decimal = ZERO
    eps: Decimal = ZERO
    edli: Decimal = ZERO


def provident_fund(wages: Decimal, rules, *, full_wage: bool, pension: bool) -> Provident:
    """The employer pays as much as the employee, and a part of that goes to the pension."""
    capped = min(wages, rules.pf_ceiling)
    base = rupees(wages if full_wage else capped)
    eps_wages = rupees(capped) if pension else ZERO
    share = rupees(base * rules.pf_rate / 100)
    eps = min(rupees(eps_wages * rules.eps_rate / 100), share)
    edli = rupees(rupees(capped) * rules.edli_rate / 100)
    return Provident(base, share, share - eps, eps_wages, eps, edli)


def insurance(wages: Decimal, paid_days: Decimal, rules) -> tuple[Decimal, Decimal]:
    """ESI: what the employee and the employer pay. The lowest paid pay nothing themselves."""
    if not wages or not paid_days:
        return ZERO, ZERO
    is_free = wages / paid_days <= rules.esi_free_daily_wage
    own = ZERO if is_free else next_rupee(wages * rules.esi_rate / 100)
    return own, next_rupee(wages * rules.esi_employer_rate / 100)


def esi_period_end(month: date) -> date:
    """ESI goes on to the end of its half year, also when the pay passes the limit before."""
    if 4 <= month.month <= 9:
        return date(month.year, 9, 30)
    return date(month.year + (month.month >= 10), 3, 31)


@dataclass
class Pay:
    lines: list[tuple[str, str, Decimal, str]]  # kind, name, amount, goes_to
    wages: Decimal
    pf: Provident
    esi_employee: Decimal
    esi_employer: Decimal
    warnings: list[str] = field(default_factory=list)


def work_out(employee, components, *, month: date, paid_days: Decimal, rules) -> Pay:
    """One month's pay. `components` are (component, full monthly amount) pairs."""
    days = Decimal(month_end(month).day)
    share = paid_days / days
    lines, earned, core = [], ZERO, ZERO
    for c, amount in components:
        if c.kind == "earning":
            earned += amount
            core += amount if c.is_wage else ZERO
            lines.append(("earning", c.name, paise(amount * share), ""))
        elif paid_days:
            lines.append(("deduction", c.name, amount, c.goes_to))
    full = wage_base(core, earned, rules.wage_floor)
    wages = paise(full * share)
    warnings = []

    pf = Provident()
    if rules.pf_on and employee.pf_member:
        born = employee.date_of_birth
        pension = employee.eps_member and not (born and whole_years(born, month) >= PENSION_AGE)
        pf = provident_fund(wages, rules, full_wage=employee.pf_on_full_wage, pension=pension)
        if not employee.uan:
            warnings.append("The UAN is missing.")
    elif rules.pf_on and ZERO < full <= rules.pf_ceiling:
        warnings.append("Wages are within the PF limit, but PF is off for this person.")

    own = theirs = ZERO
    if rules.esi_on and employee.esi_member:
        own, theirs = insurance(wages, paid_days, rules)
        if full > rules.esi_ceiling:
            last = f"{esi_period_end(month):%-d %b %Y}"
            warnings.append(f"Wages are above the ESI limit. ESI ends by {last}: then turn it off.")
    elif rules.esi_on and ZERO < full <= rules.esi_ceiling:
        warnings.append("Wages are within the ESI limit, but ESI is off for this person.")

    if pf.employee:
        lines.append(("deduction", "Provident fund (PF)", pf.employee, "pf"))
    if own:
        lines.append(("deduction", "ESI", own, "esi"))
    if not employee.bank_account:
        warnings.append("The bank account is missing.")
    return Pay([line for line in lines if line[2]], wages, pf, own, theirs, warnings)


@dataclass
class GratuityDue:
    wages: Decimal
    years: Decimal
    amount: Decimal
    is_due: bool
    due_from: date | None  # when the years are complete, if they are not yet


def _years_later(day: date, years: int) -> date:
    return add_months(day, 12 * years)


def gratuity(employee, wages: Decimal, *, on: date, rules) -> GratuityDue:
    """15 days of the last wages for each year, a month being 26 days. More than six months count
    as a year. A fixed term is paid by the exact time, from one year on."""
    end = min(on, employee.left_on) if employee.left_on else on
    start = employee.joined_on
    if end < start:
        return GratuityDue(wages, ZERO, ZERO, False, None)
    end = date.fromordinal(end.toordinal() + 1)  # the last day is worked too
    done = whole_years(start, end)
    since = _years_later(start, done)
    is_fixed = employee.type == "fixed_term"
    if is_fixed:
        year = (_years_later(start, done + 1) - since).days
        years = paise(done + Decimal((end - since).days) / year)
    else:
        over_six = end > add_months(since, 6)
        years = Decimal(done + over_six)
    needed = 1 if is_fixed else rules.gratuity_years
    waived = employee.exit_reason in ("death", "disabled")
    is_due = waived or done >= needed
    amount = min(rupees(wages * 15 / 26 * years), rules.gratuity_most)
    return GratuityDue(
        wages, years, amount, is_due, None if is_due else _years_later(start, needed)
    )
