"""What a request asks of the limits it falls under, and the answers (ADR 0010)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True, kw_only=True)
class Bucket:
    """A limit per minute, and what the request takes from it."""

    key: str
    limit: int
    cost: int
    """Requests or tokens. A bucket that is asked for nothing still refuses while it is full."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Ask:
    buckets: tuple[Bucket, ...] = ()


@dataclass(frozen=True, slots=True)
class Level:
    """How a bucket stands after the answer."""

    remaining: int
    """What could be taken from it now."""
    reset_ms: int
    """Until it is empty again, if nothing more is taken."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Admitted:
    at_ms: int
    """The store's time."""
    levels: tuple[Level, ...]
    """In the order of the buckets asked for."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Refused:
    """Nothing was taken."""

    by: Bucket
    wait_ms: int
    """Until the request would fit, if nothing else is admitted before it."""
    levels: tuple[Level, ...]


class LimitStore(Protocol):
    """Where the counters are."""

    async def admit(self, ask: Ask) -> Admitted | Refused:
        """Take everything that is asked for, or nothing."""
        ...
