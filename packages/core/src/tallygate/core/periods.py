"""The days, weeks and months that budgets count in."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

type PeriodKind = Literal["day", "week", "month"]


@dataclass(frozen=True, slots=True)
class Period:
    start: datetime
    end: datetime
    """The start of the next one."""


def period_of(kind: PeriodKind, timezone: str, now: datetime) -> Period:
    """The period that `now` is in. It starts at midnight in the time zone, and a week on Monday.

    Where the clocks change at midnight, the first moment of the day is the start.
    """
    zone = ZoneInfo(timezone)
    today = now.astimezone(zone).date()
    if kind == "day":
        first, after = today, today + timedelta(days=1)
    elif kind == "week":
        first = today - timedelta(days=today.weekday())
        after = first + timedelta(days=7)
    else:
        first = today.replace(day=1)
        after = (first + timedelta(days=31)).replace(day=1)
    return Period(_midnight(first, zone), _midnight(after, zone))


def _midnight(day: date, zone: ZoneInfo) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=zone).astimezone(UTC)
