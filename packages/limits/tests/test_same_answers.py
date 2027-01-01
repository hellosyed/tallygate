"""The scripts in Redis and the counters in memory give the same answers (ADR 0012)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from tallygate.core.money import Money
from tallygate.limits.asks import Admitted, Ask, Bucket, Hold, Slot
from tallygate.limits.memory_store import MemoryStore
from tallygate.limits.redis_store import RedisStore, connect

from .conftest import Time, ending

if TYPE_CHECKING:
    from tallygate.limits.asks import LimitStore, Refused

pytestmark = [pytest.mark.integration, pytest.mark.anyio]

REMEMBERED_MS = 300_000
"""How long a request can be settled again without correcting its tokens again."""


@dataclass(frozen=True)
class Send:
    """A new request, which asks for these amounts of each limit. `None` leaves one out."""

    requests: bool
    tokens: int | None
    slot: bool
    team: int | None
    org: int | None
    lease_ms: int


@dataclass(frozen=True)
class End:
    which: int
    spent: int
    tokens: int


@dataclass(frozen=True)
class More:
    which: int
    amount: int


@dataclass(frozen=True)
class Wait:
    ms: int


amounts = st.integers(0, 1500)
moves = st.lists(
    st.builds(
        Send,
        requests=st.booleans(),
        tokens=st.none() | amounts,
        slot=st.booleans(),
        team=st.none() | amounts,
        org=st.none() | amounts,
        lease_ms=st.integers(1, 20_000),
    )
    # The same request can end several times.
    | st.builds(End, which=st.integers(0, 5), spent=amounts, tokens=amounts)
    | st.builds(More, which=st.integers(0, 5), amount=amounts)
    | st.builds(Wait, ms=st.integers(0, 30_000) | st.just(24 * 3_600_000)),
    min_size=1,
    max_size=25,
)


@dataclass
class Side:
    store: LimitStore
    time: Time
    sent: list[tuple[Ask, Admitted]] = field(default_factory=list)
    ended: dict[str, int] = field(default_factory=dict)

    async def play(
        self, move: Send | End | More, ask: Ask | None
    ) -> Admitted | Refused | bool | None:
        if ask is not None:
            answer = await self.store.admit(ask)
            if isinstance(answer, Admitted):
                self.sent.append((ask, answer))
            return answer
        if not self.sent or isinstance(move, Send):
            return None
        old, admitted = self.sent[move.which % len(self.sent)]
        if isinstance(move, More):
            return await self.store.top_up(old.id, old.holds)
        used = {bucket.key: move.tokens for bucket in old.buckets if bucket.key.endswith("tokens")}
        if self.time.ms - self.ended.setdefault(old.id, self.time.ms) >= REMEMBERED_MS:
            # Redis forgets that it corrected the tokens by its own clock, not by this one.
            used = {}
        await self.store.settle(ending(old, admitted, move.spent, used))
        return None


def ask_for(move: Send, prefix: str) -> Ask:
    def hold(name: str, limit: int, amount: int, *, blocks: bool) -> Hold:
        return Hold(
            key=f"{prefix}:{name}",
            limit=Money(limit),
            amount=Money(amount),
            blocks=blocks,
            forget_at_ms=4_000_000_000_000,
            settled=Money(0),
        )

    buckets, holds = [], []
    if move.requests:
        buckets.append(Bucket(key=f"{prefix}:requests", limit=7, cost=1))
    if move.tokens is not None:
        buckets.append(Bucket(key=f"{prefix}:tokens", limit=1000, cost=move.tokens))
    if move.team is not None:
        holds.append(hold("team", 3000, move.team, blocks=True))
    if move.org is not None:
        holds.append(hold("org", 2000, move.org, blocks=False))
    return Ask(
        id=str(uuid.uuid4()),
        lease_ms=move.lease_ms,
        buckets=tuple(buckets),
        slots=(Slot(key=f"{prefix}:slot", limit=2),) if move.slot else (),
        holds=tuple(holds),
    )


@given(played=moves)
@settings(
    max_examples=150, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
async def test_same_answers(redis_url: str, played: list[Send | End | More | Wait]) -> None:
    time = Time()
    prefix = f"test:{uuid.uuid4()}"
    async with connect(redis_url, timeout_seconds=5) as client:
        shared, local = Side(RedisStore(client, now_ms=time), time), Side(MemoryStore(time), time)
        for move in played:
            if isinstance(move, Wait):
                time.ms += move.ms
                continue
            ask = ask_for(move, prefix) if isinstance(move, Send) else None
            assert await shared.play(move, ask) == await local.play(move, ask), move
