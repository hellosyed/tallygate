"""Counters in Redis, shared by every gateway. Each call is one script and one round trip."""

from __future__ import annotations

import json
from importlib.resources import files
from itertools import batched
from typing import TYPE_CHECKING

from redis.asyncio import BlockingConnectionPool, Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from tallygate.core.money import Money
from tallygate.limits.asks import Admitted, Level, Refused, Totals

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from tallygate.limits.asks import Ask, Hold, Limit, Settlement

_HEAD = 4
"""How many numbers come before the levels in the answer of `admit.lua`."""


def connect(url: str, *, timeout_seconds: float = 1.0, max_connections: int = 100) -> Redis:
    """A client for `RedisStore`. It connects when it is first used.

    A command is never repeated by the client: one whose answer was lost may have run, and
    running it again would count the request twice. When every connection is busy a command
    waits for one, where the default pool would fail at once.
    """
    pool = BlockingConnectionPool.from_url(
        url,
        max_connections=max_connections,
        timeout=timeout_seconds,
        socket_timeout=timeout_seconds,
        socket_connect_timeout=timeout_seconds,
        retry=Retry(NoBackoff(), 0),
    )
    return Redis.from_pool(pool)


def _script(name: str) -> str:
    folder = files("tallygate.limits")
    return "\n".join((folder / f"{part}.lua").read_text() for part in ("common", name))


class RedisStore:
    """Use a client from `connect`. `now_ms` replaces the server's time, for tests."""

    def __init__(self, client: Redis, *, now_ms: Callable[[], int] | None = None) -> None:
        self._now_ms = now_ms
        self._admit = client.register_script(_script("admit"))
        self._top_up = client.register_script(_script("top_up"))
        self._settle = client.register_script(_script("settle"))

    async def admit(self, ask: Ask) -> Admitted | Refused:
        asked = {
            **self._time(),
            "id": ask.id,
            "lease": ask.lease_ms,
            "buckets": [{"limit": one.limit, "cost": one.cost} for one in ask.buckets],
            "slots": [{"limit": one.limit} for one in ask.slots],
            "budgets": _budgets(ask.holds),
        }
        keys = [
            *(one.key for one in ask.buckets),
            *(one.key for one in ask.slots),
            *_budget_keys(ask.holds),
        ]
        answer = [int(number) for number in await self._admit(keys=keys, args=[json.dumps(asked)])]
        admitted, refused_by, wait_ms, at_ms = answer[:_HEAD]
        end = _HEAD + 3 * len(ask.buckets)
        levels = tuple(Level(*three) for three in batched(answer[_HEAD:end], 3))
        totals = tuple(Totals(*map(Money, two)) for two in batched(answer[end:], 2))
        if admitted:
            return Admitted(at_ms=at_ms, levels=levels, totals=totals)
        limits: list[Limit] = [*ask.buckets, *ask.slots, *ask.holds]
        return Refused(by=limits[refused_by - 1], wait_ms=wait_ms, levels=levels, totals=totals)

    async def top_up(self, request_id: str, holds: tuple[Hold, ...]) -> bool:
        asked = {**self._time(), "id": request_id, "budgets": _budgets(holds)}
        return bool(await self._top_up(keys=_budget_keys(holds), args=[json.dumps(asked)]))

    async def settle(self, settlement: Settlement) -> None:
        settled = {
            **self._time(),
            "id": settlement.id,
            "at": settlement.at_ms,
            "slots": len(settlement.slots),
            "budgets": len(settlement.holds),
            "spent": settlement.spent.micros,
            "buckets": [
                {
                    "limit": one.bucket.limit,
                    "reserved": one.bucket.cost,
                    "used": one.used,
                    "taken": one.taken,
                }
                for one in settlement.corrections
            ],
        }
        keys = [
            *(one.key for one in settlement.slots),
            *_budget_keys(settlement.holds),
            *(one.bucket.key for one in settlement.corrections),
            f"tallygate:corrected:{settlement.id}",
        ]
        await self._settle(keys=keys, args=[json.dumps(settled)])

    def _time(self) -> dict[str, int]:
        return {} if self._now_ms is None else {"now": self._now_ms()}


def _budget_keys(holds: Sequence[Hold]) -> list[str]:
    return [name for one in holds for name in (one.key, f"{one.key}:amounts", f"{one.key}:leases")]


def _budgets(holds: Sequence[Hold]) -> list[dict[str, int | bool]]:
    return [
        {
            "limit": one.limit.micros,
            "amount": one.amount.micros,
            "blocks": one.blocks,
            "settled": one.settled.micros,
            "forget_at": one.forget_at_ms,
        }
        for one in holds
    ]
