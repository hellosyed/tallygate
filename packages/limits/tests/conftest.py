"""Limits, keys and stores for the tests of this package."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest

from tallygate.config.documents import BudgetSpec, RateLimitSpec
from tallygate.config.snapshot import Entry, SnapshotKey
from tallygate.core.money import Money
from tallygate.limits.asks import Admitted, Ask, Bucket, Correction, Hold, Settlement, Slot
from tallygate.limits.redis_store import RedisStore, connect

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from redis.asyncio import Redis

    from tallygate.config.types import Scope
    from tallygate.limits.asks import Limit, Refused

START_MS = 1_800_000_000_000


@dataclass
class Time:
    """Milliseconds since 1970 that stand still until a test moves them."""

    ms: int = START_MS

    def __call__(self) -> int:
        return self.ms


@dataclass(frozen=True)
class Shared:
    """Counters in Redis, on a clock of the test's own."""

    client: Redis
    store: RedisStore
    time: Time
    prefix: str = field(default_factory=lambda: f"test:{uuid.uuid4()}")

    def key(self, name: str) -> str:
        """One that no other test uses."""
        return f"{self.prefix}:{name}"


@pytest.fixture
async def shared(redis_url: str) -> AsyncIterator[Shared]:
    time = Time()
    async with connect(redis_url, timeout_seconds=5) as client:
        yield Shared(client, RedisStore(client, now_ms=time), time)


def gateway_key(*lineage: str, team: str = "search", project: str = "checkout") -> SnapshotKey:
    """A key with this prefix, and the prefixes of the keys it was rotated from."""
    lineage = lineage or ("aaaaaaaa",)
    return SnapshotKey(
        id=uuid.uuid4(),
        prefix=lineage[0],
        secret_hmac="0" * 64,
        team=team,
        project=project,
        scopes=("chat",),
        allowed_routes=(),
        ip_allowlist=(),
        expires_at=None,
        lineage=lineage,
    )


def rate_limit(name: str, scope: Scope, **limits: str | int) -> Entry[RateLimitSpec]:
    spec = RateLimitSpec.model_validate({"scope": scope, "requestsPerMinute": 60, **limits})
    return Entry(id=uuid.uuid4(), name=name, spec=spec)


def budget(name: str, scope: Scope, **settings: str | int) -> Entry[BudgetSpec]:
    fields = {"scope": scope, "period": "month", "limitUsd": 1, **settings}
    return Entry(id=uuid.uuid4(), name=name, spec=BudgetSpec.model_validate(fields))


def asking(*limits: Limit, lease_ms: int = 60_000) -> Ask:
    """What one request asks for, new each time."""
    return Ask(
        id=str(uuid.uuid4()),
        lease_ms=lease_ms,
        buckets=tuple(one for one in limits if isinstance(one, Bucket)),
        slots=tuple(one for one in limits if isinstance(one, Slot)),
        holds=tuple(one for one in limits if isinstance(one, Hold)),
    )


def ending(
    ask: Ask, answer: Admitted | Refused, spent: int = 0, used: dict[str, int] | None = None
) -> Settlement:
    """The end of an admitted request that cost `spent` micro-dollars, and used so many tokens
    of the buckets with these keys."""
    assert isinstance(answer, Admitted)
    return Settlement(
        id=ask.id,
        at_ms=answer.at_ms,
        slots=ask.slots,
        holds=ask.holds,
        spent=Money(spent),
        corrections=tuple(
            Correction(bucket=bucket, used=used[bucket.key], taken=level.taken)
            for bucket, level in zip(ask.buckets, answer.levels, strict=True)
            if used and bucket.key in used
        ),
    )
