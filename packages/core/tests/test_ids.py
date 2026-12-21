from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import pairwise
from threading import Thread
from uuid import RFC_4122, UUID

from hypothesis import given
from hypothesis import strategies as st

from tallygate.core.clock import ManualClock, SystemClock
from tallygate.core.ids import IdGenerator

NOON = datetime(2026, 1, 2, 12, tzinfo=UTC)


def milliseconds(value: UUID) -> int:
    return value.int >> 80


def test_layout_follows_rfc_9562() -> None:
    value = IdGenerator(ManualClock(NOON)).new()
    assert value.version == 7
    assert value.variant == RFC_4122
    assert milliseconds(value) == int(NOON.timestamp() * 1000)


@given(st.lists(st.integers(min_value=-5_000, max_value=5_000), min_size=1, max_size=50))
def test_ids_always_increase_even_when_the_clock_steps_back(steps: list[int]) -> None:
    clock = ManualClock(NOON)
    ids = IdGenerator(clock)
    made = []
    for step in steps:
        clock.set_time(clock.now() + timedelta(milliseconds=step))
        made += [ids.new(), ids.new()]
    assert all(a < b for a, b in pairwise(made))
    assert [str(value) for value in made] == sorted(str(value) for value in made)
    assert all(value.version == 7 and value.variant == RFC_4122 for value in made)


def test_a_full_counter_borrows_the_next_millisecond() -> None:
    ids = IdGenerator(ManualClock(NOON), random_bits=lambda bits: (1 << bits) - 1)
    # The counter starts at most half full, so force it to the end to see it wrap.
    first = ids.new()
    ids._counter = (1 << 42) - 1
    second = ids.new()
    assert first < second
    assert milliseconds(second) == milliseconds(first) + 1


def test_two_generators_do_not_collide() -> None:
    clock = ManualClock(NOON)
    one, other = IdGenerator(clock), IdGenerator(clock)
    made = [generator.new() for _ in range(1_000) for generator in (one, other)]
    assert len(set(made)) == len(made)


def test_threads_can_share_a_generator() -> None:
    ids = IdGenerator(SystemClock())
    made: list[UUID] = []
    threads = [Thread(target=lambda: made.extend(ids.new() for _ in range(500))) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(set(made)) == 2_000
