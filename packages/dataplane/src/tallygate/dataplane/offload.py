"""Keeps long computations off the event loop."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

INLINE_BYTES = 256 * 1024
"""Reading or writing this much JSON takes at most about 16 ms on an M2 Pro, and usually far
less. Nothing may hold the event loop for 50 ms."""


async def offload[Result](work: Callable[[], Result], *, size: int) -> Result:
    """Do some work whose duration depends on `size` bytes, in a thread if they are many.

    Going through a thread costs more than the work itself for an ordinary request.

    A thread helps only as far as the work lets go of Python's global lock, and the JSON parser
    does so between some objects but not all. That is why `crowding` limits their number.
    """
    if size <= INLINE_BYTES:
        return work()
    return await asyncio.to_thread(work)
