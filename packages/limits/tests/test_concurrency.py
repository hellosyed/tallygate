"""Limits on the requests in progress, against real Redis (ADR 0010)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import anyio
import pytest

from tallygate.limits.asks import Admitted, Bucket, Refused, Settlement, Slot

from .conftest import asking

if TYPE_CHECKING:
    from .conftest import Shared

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


def slot(shared: Shared, limit: int, name: str = "slot") -> Slot:
    return Slot(key=shared.key(name), limit=limit)


async def test_only_so_many_at_once(shared: Shared) -> None:
    three = slot(shared, 3)
    answers: list[Admitted | Refused] = []

    async def send() -> None:
        answers.append(await shared.store.admit(asking(three)))

    async with anyio.create_task_group() as group:
        for _ in range(20):
            group.start_soon(send)
    refused = [answer for answer in answers if isinstance(answer, Refused)]
    assert len(answers) - len(refused) == 3
    assert {(answer.by, answer.wait_ms) for answer in refused} == {(three, 1000)}


async def test_a_request_that_ends_makes_room_once(shared: Shared) -> None:
    two = slot(shared, 2)
    first, second = asking(two), asking(two)
    await shared.store.admit(first)
    await shared.store.admit(second)
    for _ in range(3):
        await shared.store.settle(Settlement(id=first.id, slots=(two,)))
    assert isinstance(await shared.store.admit(asking(two)), Admitted)
    assert isinstance(await shared.store.admit(asking(two)), Refused)


async def test_what_a_dead_gateway_held_comes_back(shared: Shared) -> None:
    one = slot(shared, 1)
    await shared.store.admit(asking(one, lease_ms=5000))
    shared.time.ms += 4999
    assert isinstance(await shared.store.admit(asking(one)), Refused)
    shared.time.ms += 1
    assert isinstance(await shared.store.admit(asking(one)), Admitted)


async def test_a_refused_request_holds_nothing(shared: Shared) -> None:
    one, other = slot(shared, 1, "one"), slot(shared, 1, "other")
    rate = Bucket(key=shared.key("rate"), limit=10, cost=1)
    await shared.store.admit(asking(one))
    refused = await shared.store.admit(asking(rate, other, one))
    assert isinstance(refused, Refused)
    assert refused.by == one
    assert [level.remaining for level in refused.levels] == [10]
    assert isinstance(await shared.store.admit(asking(other)), Admitted)


async def test_a_longer_wait_for_a_rate_limit_is_what_is_told(shared: Shared) -> None:
    one = slot(shared, 1)
    rate = Bucket(key=shared.key("rate"), limit=1, cost=1)
    await shared.store.admit(asking(rate, one))
    refused = await shared.store.admit(asking(rate, one))
    assert isinstance(refused, Refused)
    assert (refused.by, refused.wait_ms) == (rate, 60_000)


async def test_nothing_is_kept_after_the_last_lease(shared: Shared) -> None:
    one = slot(shared, 1)
    await shared.store.admit(asking(one, lease_ms=5000))
    assert 5000 < await shared.client.pttl(one.key) <= 6000
