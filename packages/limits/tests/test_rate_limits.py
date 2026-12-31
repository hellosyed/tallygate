"""Limits per minute, against real Redis (ADR 0010)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import anyio
import pytest

from tallygate.limits.asks import Admitted, Bucket, Level, Refused
from tallygate.limits.redis_store import RedisStore

from .conftest import asking, ending

if TYPE_CHECKING:
    from .conftest import Shared

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


def requests(shared: Shared, limit: int, name: str = "requests") -> Bucket:
    return Bucket(key=shared.key(name), limit=limit, cost=1)


def tokens(shared: Shared, limit: int, cost: int, name: str = "tokens") -> Bucket:
    return Bucket(key=shared.key(name), limit=limit, cost=cost)


async def test_a_burst_gets_exactly_the_limit(shared: Shared) -> None:
    ask = asking(requests(shared, 60))
    answers: list[Admitted | Refused] = []

    async def send() -> None:
        answers.append(await shared.store.admit(ask))

    async with anyio.create_task_group() as group:
        for _ in range(120):
            group.start_soon(send)
    refused = [answer for answer in answers if isinstance(answer, Refused)]
    assert (len(answers) - len(refused), len(refused)) == (60, 60)
    # One request a second leaks out of 60 a minute.
    assert {answer.wait_ms for answer in refused} == {1000}


@pytest.mark.parametrize("limit", [1, 7, 60, 997])
async def test_the_wait_is_exact(shared: Shared, limit: int) -> None:
    """7 and 997 do not divide a minute: any rounding would show here."""
    ask = asking(requests(shared, limit))
    for _ in range(limit):
        assert isinstance(await shared.store.admit(ask), Admitted)
    for _ in range(3):
        refused = await shared.store.admit(ask)
        assert isinstance(refused, Refused)
        shared.time.ms += refused.wait_ms - 1
        assert isinstance(await shared.store.admit(ask), Refused)
        shared.time.ms += 1
        assert isinstance(await shared.store.admit(ask), Admitted)


async def test_a_minute_after_a_burst_there_is_room_for_another(shared: Shared) -> None:
    ask = asking(requests(shared, 7))
    for _ in range(3):
        for _ in range(7):
            assert isinstance(await shared.store.admit(ask), Admitted)
        assert isinstance(await shared.store.admit(ask), Refused)
        shared.time.ms += 60_000


async def test_all_limits_or_none(shared: Shared) -> None:
    roomy, tight = requests(shared, 10, "roomy"), requests(shared, 1, "tight")
    first = await shared.store.admit(asking(roomy, tight))
    assert isinstance(first, Admitted)
    assert [level.remaining for level in first.levels] == [9, 0]
    for _ in range(5):
        refused = await shared.store.admit(asking(roomy, tight))
        assert isinstance(refused, Refused)
        assert refused.by == tight
        assert [level.remaining for level in refused.levels] == [9, 0]


async def test_the_longest_wait_is_told(shared: Shared) -> None:
    slow, slower = requests(shared, 2, "slow"), requests(shared, 1, "slower")
    await shared.store.admit(asking(slow, slower))
    await shared.store.admit(asking(slow))
    refused = await shared.store.admit(asking(slow, slower))
    assert isinstance(refused, Refused)
    assert (refused.by, refused.wait_ms) == (slower, 60_000)


async def test_tokens_are_taken_by_their_number(shared: Shared) -> None:
    answer = await shared.store.admit(asking(tokens(shared, 1000, 400)))
    assert isinstance(answer, Admitted)
    assert answer.at_ms == shared.time.ms
    assert answer.levels == (Level(remaining=600, reset_ms=24_000, taken=400),)
    refused = await shared.store.admit(asking(tokens(shared, 1000, 601)))
    assert isinstance(refused, Refused)
    assert refused.wait_ms == 60


async def test_more_than_a_minutes_worth_waits_for_an_empty_bucket(shared: Shared) -> None:
    """It would never fit otherwise. What follows then waits for all of it."""
    large, small = tokens(shared, 1000, 3000), tokens(shared, 1000, 1)
    assert isinstance(await shared.store.admit(asking(small)), Admitted)
    refused = await shared.store.admit(asking(large))
    assert isinstance(refused, Refused)
    shared.time.ms += refused.wait_ms
    admitted = await shared.store.admit(asking(large))
    assert isinstance(admitted, Admitted)
    assert admitted.levels == (Level(remaining=0, reset_ms=180_000, taken=3001),)
    after = await shared.store.admit(asking(small))
    assert isinstance(after, Refused)
    assert after.wait_ms == 120_060


async def test_nothing_from_a_bucket_that_is_full(shared: Shared) -> None:
    """Output whose size is not known before is counted afterwards, so a full bucket refuses."""
    unknown = tokens(shared, 1000, 0)
    assert isinstance(await shared.store.admit(asking(unknown)), Admitted)
    assert await shared.client.exists(unknown.key) == 0
    await shared.store.admit(asking(tokens(shared, 1000, 1000)))
    assert isinstance(await shared.store.admit(asking(unknown)), Refused)


async def test_a_clock_that_steps_back_does_not_lock_the_limit(shared: Shared) -> None:
    ask = asking(requests(shared, 60))
    for _ in range(60):
        await shared.store.admit(ask)
    shared.time.ms -= 3_600_000
    refused = await shared.store.admit(ask)
    assert isinstance(refused, Refused)
    shared.time.ms += refused.wait_ms
    assert isinstance(await shared.store.admit(ask), Refused)
    shared.time.ms += 3_600_000
    assert isinstance(await shared.store.admit(ask), Admitted)


async def test_an_empty_bucket_is_forgotten(shared: Shared) -> None:
    ask = asking(requests(shared, 60))
    await shared.store.admit(ask)
    left = await shared.client.pttl(ask.buckets[0].key)
    assert 1000 < left <= 2000


async def remaining(shared: Shared, bucket: Bucket) -> int:
    looking = Bucket(key=bucket.key, limit=bucket.limit, cost=0)
    return (await shared.store.admit(asking(looking))).levels[0].remaining


@pytest.mark.parametrize(("used", "left"), [(100, 900), (400, 600), (700, 300), (1500, 0)])
async def test_tokens_are_corrected_once(shared: Shared, used: int, left: int) -> None:
    bucket = tokens(shared, 1000, 400)
    ask = asking(bucket)
    ended = ending(ask, await shared.store.admit(ask), used={bucket.key: used})
    for _ in range(3):
        await shared.store.settle(ended)
        assert await remaining(shared, bucket) == left


async def test_a_correction_never_takes_away_what_others_took(shared: Shared) -> None:
    """The first request has leaked out by the time it ends. What is left is the second's."""
    bucket = tokens(shared, 1000, 900)
    ask = asking(bucket)
    first = await shared.store.admit(ask)
    shared.time.ms += 60_000
    await shared.store.admit(asking(tokens(shared, 1000, 800)))
    await shared.store.settle(ending(ask, first, used={bucket.key: 0}))
    assert await remaining(shared, bucket) == 200


async def test_a_correction_gives_back_only_what_has_not_leaked(shared: Shared) -> None:
    bucket = tokens(shared, 1000, 900)
    ask = asking(bucket)
    first = await shared.store.admit(ask)
    shared.time.ms += 30_000
    await shared.store.admit(asking(tokens(shared, 1000, 100)))
    assert await remaining(shared, bucket) == 500
    await shared.store.settle(ending(ask, first, used={bucket.key: 300}))
    # 400 of the first were left, and it gets those back. The 100 of the second stay.
    assert await remaining(shared, bucket) == 900


async def test_a_correction_after_the_bucket_was_forgotten(shared: Shared) -> None:
    bucket = tokens(shared, 1000, 900)
    ask = asking(bucket)
    first = await shared.store.admit(ask)
    await shared.client.delete(bucket.key)
    shared.time.ms += 90_000
    await shared.store.admit(asking(tokens(shared, 1000, 950)))
    await shared.store.settle(ending(ask, first, used={bucket.key: 0}))
    assert await remaining(shared, bucket) == 50


async def test_the_time_is_the_servers(shared: Shared) -> None:
    """Gateways whose clocks disagree still count the same minute."""
    store = RedisStore(shared.client)
    seconds, micros = await shared.client.time()
    answer = await store.admit(asking(requests(shared, 60)))
    assert isinstance(answer, Admitted)
    assert 0 <= answer.at_ms - (seconds * 1000 + micros // 1000) < 5000
