"""UUIDv7 ids, which sort by the time they were made.

Python gained `uuid.uuid7` in 3.14, after the versions supported here.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    from collections.abc import Callable

    from tallygate.core.clock import Clock

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MILLISECOND = timedelta(milliseconds=1)

# RFC 9562, section 5.7: 48 bits of time, then the version, 12 bits, the variant and 62 bits.
# The 12 bits and the first 30 of the 62 hold a counter, as section 6.2 method 1 allows.
_COUNTER_BITS = 42
_COUNTER_LOW_BITS = 30
_RANDOM_BITS = 32
_VERSION = 0b0111
_VARIANT = 0b10


class IdGenerator:
    """Makes ids that strictly increase for as long as the generator lives.

    A counter orders ids made in the same millisecond. If the clock steps back, the
    generator stays on its latest millisecond until the clock catches up.
    """

    def __init__(self, clock: Clock, random_bits: Callable[[int], int] = secrets.randbits) -> None:
        self._clock = clock
        self._random_bits = random_bits
        self._lock = Lock()
        self._millisecond = -1
        self._counter = 0

    def new(self) -> UUID:
        with self._lock:
            now = (self._clock.now() - _EPOCH) // _MILLISECOND
            if now > self._millisecond:
                self._start(now)
            elif self._counter + 1 < 1 << _COUNTER_BITS:
                self._counter += 1
            else:
                self._start(self._millisecond + 1)
            millisecond, counter = self._millisecond, self._counter
        high = millisecond << 16 | _VERSION << 12 | counter >> _COUNTER_LOW_BITS
        low = (
            _VARIANT << 62
            | (counter & (1 << _COUNTER_LOW_BITS) - 1) << _RANDOM_BITS
            | self._random_bits(_RANDOM_BITS)
        )
        return UUID(int=high << 64 | low)

    def _start(self, millisecond: int) -> None:
        self._millisecond = millisecond
        # A random start keeps processes that share a millisecond apart. Leaving the top bit
        # clear keeps room for two trillion more ids before the counter is full.
        self._counter = self._random_bits(_COUNTER_BITS - 1)
