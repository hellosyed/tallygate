"""What a request asks of the limits it falls under, and the answers (ADR 0010)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from tallygate.core.money import Money


@dataclass(frozen=True, slots=True, kw_only=True)
class Bucket:
    """A limit per minute, and what the request takes from it."""

    key: str
    limit: int
    cost: int
    """Requests or tokens. A bucket that is asked for nothing still refuses while it is full."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Slot:
    """A limit on the requests in progress, of which the request is one."""

    key: str
    limit: int


@dataclass(frozen=True, slots=True, kw_only=True)
class Hold:
    """A budget in its current period, and what the request reserves of it."""

    key: str
    limit: Money
    amount: Money
    blocks: bool
    """Whether it refuses a request that it has no room for."""
    forget_at_ms: int
    """When its counters can go. Some time after the period, for requests that end late."""
    settled: Money
    """What to start from if the store has no counters for it."""


type Limit = Bucket | Slot | Hold


@dataclass(frozen=True, slots=True, kw_only=True)
class Ask:
    id: str
    """The request's. What it holds is kept under this."""
    lease_ms: int
    """How long it can hold it. Longer than any request takes, so a lease that ends belongs to
    a gateway that died."""
    buckets: tuple[Bucket, ...] = ()
    slots: tuple[Slot, ...] = ()
    holds: tuple[Hold, ...] = ()


@dataclass(frozen=True, slots=True)
class Level:
    """How a bucket stands after the answer."""

    remaining: int
    """What could be taken from it now."""
    reset_ms: int
    """Until it is empty again, if nothing more is taken."""
    taken: int = 0
    """All that was ever taken, this request included. It tells, when the request ends, what
    others have taken since."""


@dataclass(frozen=True, slots=True)
class Totals:
    """How a budget stands after the answer."""

    spent: Money
    reserved: Money


@dataclass(frozen=True, slots=True, kw_only=True)
class Admitted:
    at_ms: int
    """The store's time."""
    levels: tuple[Level, ...]
    """In the order of the buckets asked for."""
    totals: tuple[Totals, ...]
    """In the order of the budgets asked for."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Refused:
    """Nothing was taken."""

    by: Limit
    wait_ms: int
    """Until the request would fit, if nothing else is admitted before it. For a slot it is
    only a time to try again, and for a budget it is 0: waiting does not help."""
    levels: tuple[Level, ...]
    totals: tuple[Totals, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class Correction:
    """What a request really used of a bucket."""

    bucket: Bucket
    """As it was asked for."""
    used: int
    taken: int
    """From the level in the answer."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Settlement:
    """How an admitted request ended."""

    id: str
    at_ms: int
    """When it was admitted, by the store's time."""
    slots: tuple[Slot, ...] = ()
    holds: tuple[Hold, ...] = ()
    spent: Money
    """What it cost. Zero releases what was reserved."""
    corrections: tuple[Correction, ...] = ()


class LimitStore(Protocol):
    """Where the counters are."""

    async def admit(self, ask: Ask) -> Admitted | Refused:
        """Take everything that is asked for, or nothing. Must not be repeated."""
        ...

    async def top_up(self, request_id: str, holds: tuple[Hold, ...]) -> bool:
        """Reserve the amounts once more for a request that holds some already, in every budget
        or in none. Must not be repeated."""
        ...

    async def settle(self, settlement: Settlement) -> None:
        """Give back what the request held, and count what it used. Can be repeated: only the
        first time counts. A request whose lease has ended is still counted."""
        ...
