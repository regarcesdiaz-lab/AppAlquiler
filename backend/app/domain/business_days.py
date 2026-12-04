"""Business days in the Dominican Republic: Monday to Friday, except holidays. Pure functions."""

import datetime as dt
from zoneinfo import ZoneInfo

from app.domain.holidays import HolidayCalendar

FRIDAY = 5


def is_business_day(day: dt.date, holidays: HolidayCalendar) -> bool:
    return day.isoweekday() <= FRIDAY and not holidays.is_holiday(day)


def add_business_days(
    start: dt.datetime, days: int, holidays: HolidayCalendar, zone: ZoneInfo
) -> dt.datetime:
    """The moment ``days`` full business days have passed since ``start``.

    Friday 10:00 + 3 = Wednesday 10:00. What starts on a weekend or a holiday counts from the
    beginning of the next business day: Sunday + 3 = Thursday 00:00.
    """
    if start.tzinfo is None or start.utcoffset() is None:
        raise ValueError("Datetimes must be timezone-aware")
    local = start.astimezone(zone)
    day, time = local.date(), local.time()
    if not is_business_day(day, holidays):
        time = dt.time(0)
        while not is_business_day(day, holidays):
            day += dt.timedelta(days=1)
    for _ in range(days):
        day += dt.timedelta(days=1)
        while not is_business_day(day, holidays):
            day += dt.timedelta(days=1)
    return dt.datetime.combine(day, time, tzinfo=zone)
