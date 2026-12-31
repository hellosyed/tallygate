"""Admitting with Redis and without it (ADR 0012). Redis is a store that can be broken."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, override

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from tallygate.config.budget_state import BudgetState, SettledTotal
from tallygate.config.types import Scope
from tallygate.core.clock import ManualClock
from tallygate.core.errors import BudgetExceededError, LimitsUnavailableError, RateLimitedError
from tallygate.core.money import Money
from tallygate.limits.limiter import Limiter, Need, Patience
from tallygate.limits.memory_store import MemoryStore
from tallygate.limits.rules import Applying

from .conftest import budget, rate_limit

if TYPE_CHECKING:
    from tallygate.config.documents import BudgetSpec
    from tallygate.config.snapshot import Entry
    from tallygate.limits.asks import Admitted, Ask, Hold, Refused, Settlement
    from tallygate.limits.limiter import Grant

pytestmark = pytest.mark.anyio

ORG = Scope(org=True)
NOW = datetime(2027, 1, 15, 12, tzinfo=UTC)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
IMPATIENT = Patience(answer=0.05, settling=(0.01, 0.01), closing=1.0)


class Breakable(MemoryStore):
    """Stands in for Redis."""

    def __init__(self, clock: ManualClock) -> None:
        super().__init__(lambda: (clock.now() - EPOCH) // timedelta(milliseconds=1))
        self.is_down = False
        self.loses_answers = False
        self.hangs = False
        self.calls = 0
        self.settled: list[Settlement] = []

    async def _reach(self) -> None:
        self.calls += 1
        if self.is_down:
            raise RedisConnectionError("down")

    async def _answer(self) -> None:
        if self.loses_answers:
            raise RedisConnectionError("lost")
        if self.hangs:
            await asyncio.sleep(60)

    @override
    async def admit(self, ask: Ask) -> Admitted | Refused:
        await self._reach()
        answer = await super().admit(ask)
        await self._answer()
        return answer

    @override
    async def top_up(self, request_id: str, holds: tuple[Hold, ...]) -> bool:
        await self._reach()
        return await super().top_up(request_id, holds)

    @override
    async def settle(self, settlement: Settlement) -> None:
        await self._reach()
        self.settled.append(settlement)
        await super().settle(settlement)


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock(NOW)


@pytest.fixture
def redis(clock: ManualClock) -> Breakable:
    return Breakable(clock)


@pytest.fixture
def limiter(redis: Breakable, clock: ManualClock) -> Limiter:
    return Limiter(redis, clock, patience=IMPATIENT)


async def admit(limiter: Limiter, applying: Applying, micros: int = 0) -> Grant:
    need = Need(input_tokens=100, output_tokens=200, cost=Money(micros))
    return await limiter.admit(str(uuid.uuid4()), applying, need, longest=30)


async def finish(limiter: Limiter, grant: Grant, spent: int = 0) -> None:
    await grant.end(spent=Money(spent), input_tokens=10, output_tokens=20)
    await limiter.aclose()


def spending(**settings: str | int) -> Applying:
    return Applying(budgets=(budget("monthly", ORG, **settings),))


DOLLAR = 1_000_000


async def test_the_answer_over_a_rate_limit(limiter: Limiter) -> None:
    limits = Applying((rate_limit("burst", ORG, requestsPerMinute=2, inputTokensPerMinute=1000),))
    first = await admit(limiter, limits)
    assert first.headers == {
        "x-ratelimit-limit-requests": "2",
        "x-ratelimit-remaining-requests": "1",
        "x-ratelimit-reset-requests": "30s",
        "x-ratelimit-limit-input-tokens": "1000",
        "x-ratelimit-remaining-input-tokens": "900",
        "x-ratelimit-reset-input-tokens": "6s",
    }
    await admit(limiter, limits)
    with pytest.raises(RateLimitedError, match="'burst' allows 2 requests per minute") as refused:
        await admit(limiter, limits)
    assert refused.value.retry_after == timedelta(seconds=30)
    assert refused.value.headers["x-ratelimit-remaining-requests"] == "0"


async def test_the_tightest_limit_is_told(limiter: Limiter) -> None:
    loose = rate_limit("loose", ORG, requestsPerMinute=100)
    tight = rate_limit("tight", ORG, requestsPerMinute=5)
    for limits in ((loose, tight), (tight, loose)):
        grant = await admit(limiter, Applying(limits))
        assert grant.headers["x-ratelimit-limit-requests"] == "5"


async def test_the_answer_when_too_many_are_in_progress(limiter: Limiter) -> None:
    limits = Applying((rate_limit("few", ORG, maxConcurrent=1),))
    grant = await admit(limiter, limits)
    with pytest.raises(RateLimitedError, match="allows 1 requests at the same time") as refused:
        await admit(limiter, limits)
    assert refused.value.retry_after == timedelta(seconds=1)
    await finish(limiter, grant)
    await admit(limiter, limits)


async def test_the_answer_over_a_budget(limiter: Limiter) -> None:
    limits = spending(limitUsd=1)
    await admit(limiter, limits, 750_000)
    with pytest.raises(BudgetExceededError) as refused:
        await admit(limiter, limits, 250_001)
    assert refused.value.message == (
        "The budget 'monthly' has $0.250000 left, and this request could cost up to $0.250001. "
        "It starts again at 2027-02-01T00:00:00Z. A lower output limit makes a request cost less."
    )
    assert refused.value.retry_after is None


async def test_a_new_period_starts_empty(limiter: Limiter, clock: ManualClock) -> None:
    limits = spending(period="day")
    await admit(limiter, limits, DOLLAR)
    with pytest.raises(BudgetExceededError):
        await admit(limiter, limits, 1)
    clock.advance(timedelta(hours=12))
    await admit(limiter, limits, DOLLAR)


async def test_tokens_and_costs_are_settled(limiter: Limiter, redis: Breakable) -> None:
    limits = Applying(
        (rate_limit("tokens", ORG, inputTokensPerMinute=1000, outputTokensPerMinute=1000),),
        (budget("monthly", ORG),),
    )
    grant = await admit(limiter, limits, DOLLAR)
    await finish(limiter, grant, 400_000)
    again = await admit(limiter, limits, 600_000)
    assert again.headers["x-ratelimit-remaining-output-tokens"] == "780"
    with pytest.raises(BudgetExceededError):
        await admit(limiter, spending(), DOLLAR + 1)
    assert [one.spent for one in redis.settled] == [Money(400_000)]


async def test_a_settlement_is_tried_again(limiter: Limiter, redis: Breakable) -> None:
    limits = spending()
    grant = await admit(limiter, limits, DOLLAR)
    redis.is_down = True
    await grant.end(spent=Money(1), input_tokens=0, output_tokens=0)
    await asyncio.sleep(0.005)
    redis.is_down = False
    await limiter.aclose()
    assert len(redis.settled) == 1
    await admit(limiter, limits, DOLLAR - 1)


async def test_a_settlement_is_given_up_in_the_end(
    limiter: Limiter, redis: Breakable, caplog: pytest.LogCaptureFixture
) -> None:
    grant = await admit(limiter, spending(), DOLLAR)
    redis.is_down = True
    await finish(limiter, grant, 123)
    assert "its cost of 123 micro-dollars is not counted" in caplog.text


async def test_closing_does_not_wait_for_ever(redis: Breakable, clock: ManualClock) -> None:
    patience = Patience(settling=(60.0,), closing=0.01)
    limiter = Limiter(redis, clock, patience=patience)
    grant = await admit(limiter, spending(), 1)
    redis.is_down = True
    await grant.end(spent=Money(0), input_tokens=0, output_tokens=0)
    async with asyncio.timeout(1):
        await limiter.aclose()


async def test_open_limits_are_counted_here_without_redis(
    limiter: Limiter, redis: Breakable, caplog: pytest.LogCaptureFixture
) -> None:
    redis.is_down = True
    limits = Applying((rate_limit("burst", ORG, requestsPerMinute=2),))
    for _ in range(2):
        await admit(limiter, limits)
    with pytest.raises(RateLimitedError):
        await admit(limiter, limits)
    # Only the first one asked, and it is said once.
    assert redis.calls == 1
    assert caplog.text.count("counting limits in this process") == 1


@pytest.mark.parametrize(
    ("limits", "refuses"),
    [
        (Applying((rate_limit("one", ORG, onStoreFailure="fail_closed"),)), True),
        (spending(onStoreFailure="fail_closed"), True),
        (spending(onStoreFailure="fail_closed", action="alert"), False),
        (
            Applying(
                (rate_limit("one", ORG),), (budget("two", ORG, onStoreFailure="fail_closed"),)
            ),
            True,
        ),
        (spending(), False),
    ],
)
async def test_closed_limits_refuse_without_redis(
    limiter: Limiter, redis: Breakable, limits: Applying, refuses: bool
) -> None:
    redis.is_down = True
    for _ in range(2):
        if refuses:
            with pytest.raises(LimitsUnavailableError) as refused:
                await admit(limiter, limits)
            assert refused.value.retry_after == timedelta(seconds=1)
        else:
            await admit(limiter, limits)


async def test_no_redis_at_all(clock: ManualClock) -> None:
    limiter, limits = Limiter(None, clock), spending()
    grant = await admit(limiter, limits, DOLLAR)
    with pytest.raises(BudgetExceededError):
        await admit(limiter, limits, 1)
    await finish(limiter, grant)
    await admit(limiter, limits, DOLLAR)
    with pytest.raises(LimitsUnavailableError):
        await admit(limiter, spending(onStoreFailure="fail_closed"))


async def test_one_request_a_second_tries_redis_again(
    limiter: Limiter, redis: Breakable, clock: ManualClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    redis.is_down = True
    limits = spending()
    for _ in range(3):
        await admit(limiter, limits)
    clock.advance(timedelta(seconds=1))
    for _ in range(3):
        await admit(limiter, limits)
    assert redis.calls == 2
    redis.is_down = False
    await admit(limiter, limits)
    assert redis.calls == 2
    clock.advance(timedelta(seconds=1))
    for _ in range(3):
        await admit(limiter, limits)
    assert redis.calls == 5
    assert "Redis answers again" in caplog.text


async def test_local_budgets_start_from_the_most_that_is_known(
    limiter: Limiter, redis: Breakable, clock: ManualClock
) -> None:
    limits = spending()
    entry: Entry[BudgetSpec] = limits.budgets[0]
    start = datetime(2027, 1, 1, tzinfo=UTC)
    total = SettledTotal(budget=entry.id, period_start=start, spent_micros=300_000)
    limiter.know_settled(BudgetState(totals=(total,)))
    await finish(limiter, await admit(limiter, limits, 500_000), 500_000)
    await admit(limiter, limits)  # Redis tells that 800,000 are spent.
    redis.is_down = True
    with pytest.raises(BudgetExceededError, match=r"has \$0.200000 left"):
        await admit(limiter, limits, 200_001)
    await finish(limiter, await admit(limiter, limits, 200_000), 150_000)
    with pytest.raises(BudgetExceededError, match=r"has \$0.050000 left"):
        await admit(limiter, limits, 50_001)


async def test_a_lost_answer_is_settled_in_redis_too(limiter: Limiter, redis: Breakable) -> None:
    """The reservation was made, and must not stay until its lease ends."""
    limits = spending()
    redis.loses_answers = True
    grant = await admit(limiter, limits, DOLLAR)
    redis.loses_answers = False
    await finish(limiter, grant, 400_000)
    assert [one.spent for one in redis.settled] == [Money(400_000)]
    await admit(limiter, limits, 600_000)


@pytest.mark.parametrize("limits", [spending(onStoreFailure="fail_closed"), spending(limitUsd=0)])
async def test_a_refusal_after_a_lost_answer_releases_it(
    limiter: Limiter, redis: Breakable, limits: Applying
) -> None:
    redis.loses_answers = True
    with pytest.raises((LimitsUnavailableError, BudgetExceededError)):
        await admit(limiter, limits, 1)
    await limiter.aclose()
    assert [one.spent for one in redis.settled] == [Money(0)]


async def test_a_slow_answer_counts_as_none(limiter: Limiter, redis: Breakable) -> None:
    redis.hangs = True
    async with asyncio.timeout(1):
        await admit(limiter, spending())


async def test_a_caller_that_leaves_while_waiting_for_redis(
    redis: Breakable, clock: ManualClock
) -> None:
    limiter = Limiter(redis, clock, patience=Patience(answer=60))
    redis.hangs = True
    waiting = asyncio.create_task(admit(limiter, spending(), 1))
    await asyncio.sleep(0.01)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    await limiter.aclose()
    assert [one.spent for one in redis.settled] == [Money(0)]


@pytest.mark.parametrize("starts_down", [False, True])
async def test_top_ups(limiter: Limiter, redis: Breakable, starts_down: bool) -> None:
    redis.is_down = starts_down
    grant = await admit(limiter, spending(), 400_000)
    assert await grant.top_up()
    assert not await grant.top_up()


@pytest.mark.parametrize(("on_failure", "passes"), [("fail_open", True), ("fail_closed", False)])
async def test_top_ups_when_redis_goes_away(
    limiter: Limiter, redis: Breakable, on_failure: str, passes: bool
) -> None:
    grant = await admit(limiter, spending(onStoreFailure=on_failure), DOLLAR)
    redis.is_down = True
    assert await grant.top_up() is passes
    assert await grant.top_up() is passes
    assert redis.calls == 2


async def test_a_request_without_budgets_needs_no_top_up(
    limiter: Limiter, redis: Breakable
) -> None:
    grant = await admit(limiter, Applying((rate_limit("one", ORG),)))
    assert await grant.top_up()
    assert redis.calls == 1
