from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tallygate.core.periods import period_of

if TYPE_CHECKING:
    from tallygate.core.periods import PeriodKind


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(UTC)


@pytest.mark.parametrize(
    ("kind", "zone", "now", "start", "end"),
    [
        ("day", "UTC", "2027-01-01T00:00Z", "2027-01-01T00:00Z", "2027-01-02T00:00Z"),
        ("day", "UTC", "2027-01-01T23:59Z", "2027-01-01T00:00Z", "2027-01-02T00:00Z"),
        ("week", "UTC", "2027-01-01T12:00Z", "2026-12-28T00:00Z", "2027-01-04T00:00Z"),
        ("month", "UTC", "2027-02-10T12:00Z", "2027-02-01T00:00Z", "2027-03-01T00:00Z"),
        ("month", "UTC", "2026-12-31T23:00Z", "2026-12-01T00:00Z", "2027-01-01T00:00Z"),
        # Already the next day, week and month in Oslo.
        ("month", "Europe/Oslo", "2026-12-31T23:00Z", "2026-12-31T23:00Z", "2027-01-31T23:00Z"),
        # The clocks go forward in March, so the month is an hour short.
        ("month", "Europe/Oslo", "2027-03-05T12:00Z", "2027-02-28T23:00Z", "2027-03-31T22:00Z"),
        # In Santiago the clocks go forward at midnight: that day starts at one o'clock.
        ("day", "America/Santiago", "2026-09-06T12:00Z", "2026-09-06T04:00Z", "2026-09-07T03:00Z"),
    ],
)
def test_periods(kind: PeriodKind, zone: str, now: str, start: str, end: str) -> None:
    period = period_of(kind, zone, at(now))
    assert (period.start, period.end) == (at(start), at(end))


@given(
    kind=st.sampled_from(["day", "week", "month"]),
    zone=st.sampled_from(
        [
            "UTC",
            "Europe/Oslo",
            "America/Santiago",
            "America/Havana",
            "Asia/Kathmandu",
            "Asia/Beirut",
        ]
    ),
    now=st.datetimes(datetime(2020, 1, 1), datetime(2035, 1, 1), timezones=st.just(UTC)),  # noqa: DTZ001
)
def test_every_moment_is_in_one_period(kind: PeriodKind, zone: str, now: datetime) -> None:
    period = period_of(kind, zone, now)
    assert period.start <= now < period.end
    assert period_of(kind, zone, period.start) == period
    assert period_of(kind, zone, period.end).start == period.end
