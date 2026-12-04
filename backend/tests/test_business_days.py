"""Business days in the Dominican Republic (how long an unreviewed receipt holds reminders)."""

import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from app.domain.business_days import add_business_days, is_business_day
from app.domain.holidays import load_holidays

SD = ZoneInfo("America/Santo_Domingo")


def at(month: int, day: int, hour: int = 0, minute: int = 0) -> dt.datetime:
    return dt.datetime(2026, month, day, hour, minute, tzinfo=SD)


def test_weekends_and_holidays_are_not_business_days() -> None:
    days = {
        dt.date(2026, 11, 23): True,  # Monday
        dt.date(2026, 11, 28): False,  # Saturday: contact day, but not a business day
        dt.date(2026, 11, 29): False,
        dt.date(2026, 11, 9): False,  # Constitution Day, observed
        dt.date(2026, 12, 25): False,
    }
    assert {d: is_business_day(d, load_holidays()) for d in days} == days


@pytest.mark.parametrize(
    ("start", "expected"),
    [
        (at(11, 23, 10), at(11, 26, 10)),  # Monday → Thursday, same time
        (at(11, 27, 10), at(12, 2, 10)),  # Friday → Wednesday
        (at(11, 28, 10), at(12, 3)),  # Saturday counts from Monday 00:00
        (at(11, 6, 9, 30), at(11, 12, 9, 30)),  # the 9th is a holiday
        (at(12, 25, 12), at(12, 31)),  # Christmas (Friday) counts from Monday
    ],
)
def test_three_business_days(start: dt.datetime, expected: dt.datetime) -> None:
    result = add_business_days(start.astimezone(dt.UTC), 3, load_holidays(), SD)
    assert result == expected


def test_needs_an_aware_datetime() -> None:
    with pytest.raises(ValueError, match="aware"):
        add_business_days(at(11, 23).replace(tzinfo=None), 3, load_holidays(), SD)
