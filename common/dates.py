import calendar
from datetime import date, datetime, time, timedelta

from django.utils import timezone


def financial_year(day: date) -> tuple[date, date]:
    """The Indian financial year (1 April to 31 March) containing `day`."""
    start = day.year if day.month >= 4 else day.year - 1
    return date(start, 4, 1), date(start + 1, 3, 31)


def financial_year_label(day: date) -> str:
    start, end = financial_year(day)
    return f"{start:%y}-{end:%y}"


def day_bounds(start: date, end: date) -> tuple[datetime, datetime]:
    """Local days as a half-open datetime range, so date filters can use an index."""
    tz = timezone.get_current_timezone()
    return (
        datetime.combine(start, time.min, tz),
        datetime.combine(end + timedelta(days=1), time.min, tz),
    )


def add_months(start: datetime, months: int) -> datetime:
    """The same day `months` later, or the last day of that month if it is shorter."""
    index = start.month - 1 + months
    year, month = start.year + index // 12, index % 12 + 1
    return start.replace(
        year=year, month=month, day=min(start.day, calendar.monthrange(year, month)[1])
    )
