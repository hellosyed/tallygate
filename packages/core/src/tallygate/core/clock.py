"""The time, behind an interface, so tests can move it instead of sleeping."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Protocol


class Clock(Protocol):
    """Code that needs the time takes one of these instead of calling `datetime.now`."""

    def now(self) -> datetime:
        """The current time in UTC. It can jump in either direction."""
        ...

    def monotonic(self) -> float:
        """Seconds from an arbitrary start. Never goes back, so use it to measure durations."""
        ...


class SystemClock:
    """The real clock."""

    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        return time.monotonic()


class ManualClock:
    """A clock that stands still until a test moves it."""

    def __init__(self, start: datetime) -> None:
        self._now = _utc(start)
        self._monotonic = 0.0

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._monotonic

    def advance(self, by: timedelta) -> None:
        """Let time pass."""
        if by < timedelta(0):
            raise ValueError("time does not pass backwards; use set_time to correct the clock")
        self._now += by
        self._monotonic += by.total_seconds()

    def set_time(self, to: datetime) -> None:
        """Correct the wall clock, as time synchronisation does, without any time passing."""
        self._now = _utc(to)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("a time needs a time zone")
    return value.astimezone(UTC)
