from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from tallygate.core.clock import Clock, ManualClock, SystemClock

NOON = datetime(2026, 1, 2, 12, tzinfo=UTC)


def test_system_clock_reports_utc_and_moves_forward() -> None:
    clock: Clock = SystemClock()
    before = datetime.now(UTC)
    first = clock.monotonic()
    assert before <= clock.now() <= datetime.now(UTC)
    assert clock.now().tzinfo is UTC
    assert clock.monotonic() >= first


def test_manual_clock_only_moves_when_told() -> None:
    clock = ManualClock(NOON)
    started = clock.monotonic()
    assert clock.now() == clock.now() == NOON

    clock.advance(timedelta(seconds=90))
    assert clock.now() == NOON + timedelta(seconds=90)
    assert clock.monotonic() - started == 90

    with pytest.raises(ValueError, match="backwards"):
        clock.advance(timedelta(seconds=-1))


def test_setting_the_wall_clock_leaves_elapsed_time_alone() -> None:
    """Real machines do this when their time is corrected, so timeouts must not depend on it."""
    clock = ManualClock(NOON)
    started = clock.monotonic()
    clock.set_time(NOON - timedelta(hours=1))
    assert clock.now() == NOON - timedelta(hours=1)
    assert clock.monotonic() == started


def test_manual_clock_normalises_to_utc_and_refuses_naive_times() -> None:
    offset = datetime(2026, 1, 2, 13, tzinfo=timezone(timedelta(hours=1)))
    assert ManualClock(offset).now().tzinfo is UTC
    assert ManualClock(offset).now() == NOON
    with pytest.raises(ValueError, match="time zone"):
        ManualClock(datetime(2026, 1, 2))  # noqa: DTZ001
