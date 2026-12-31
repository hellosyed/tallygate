"""Counters in Redis, shared by every gateway. Each call is one script and one round trip."""

from __future__ import annotations

import json
from importlib.resources import files
from typing import TYPE_CHECKING

from redis.asyncio import BlockingConnectionPool, Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from tallygate.limits.asks import Admitted, Level, Refused

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from tallygate.limits.asks import Ask, Bucket, Settlement, Slot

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
    return (files("tallygate.limits") / f"{name}.lua").read_text()


class RedisStore:
    """Use a client from `connect`. `now_ms` replaces the server's time, for tests."""

    def __init__(self, client: Redis, *, now_ms: Callable[[], int] | None = None) -> None:
        self._now_ms = now_ms
        self._admit = client.register_script(_script("admit"))
        self._settle = client.register_script(_script("settle"))

    async def admit(self, ask: Ask) -> Admitted | Refused:
        asked = {
            **self._time(),
            "id": ask.id,
            "lease": ask.lease_ms,
            "buckets": [{"limit": one.limit, "cost": one.cost} for one in ask.buckets],
            "slots": [{"limit": one.limit} for one in ask.slots],
        }
        limits: list[Bucket | Slot] = [*ask.buckets, *ask.slots]
        answer = [
            int(number)
            for number in await self._admit(
                keys=[one.key for one in limits], args=[json.dumps(asked)]
            )
        ]
        admitted, refused_by, wait_ms, at_ms = answer[:_HEAD]
        levels = _levels(answer[_HEAD:])
        if admitted:
            return Admitted(at_ms=at_ms, levels=levels)
        return Refused(by=limits[refused_by - 1], wait_ms=wait_ms, levels=levels)

    async def settle(self, settlement: Settlement) -> None:
        settled = {"id": settlement.id, "slots": len(settlement.slots)}
        await self._settle(keys=[one.key for one in settlement.slots], args=[json.dumps(settled)])

    def _time(self) -> dict[str, int]:
        return {} if self._now_ms is None else {"now": self._now_ms()}


def _levels(numbers: Sequence[int]) -> tuple[Level, ...]:
    return tuple(
        Level(remaining, reset_ms)
        for remaining, reset_ms in zip(numbers[::2], numbers[1::2], strict=True)
    )
