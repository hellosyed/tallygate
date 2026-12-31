"""Budget reservations, against real Redis (ADR 0010)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import anyio
import pytest

from tallygate.core.money import Money
from tallygate.limits.asks import Admitted, Bucket, Hold, Refused, Slot, Totals

from .conftest import START_MS, asking

if TYPE_CHECKING:
    from .conftest import Shared

pytestmark = [pytest.mark.integration, pytest.mark.anyio]

FORGET_AT_MS = 4_000_000_000_000


def hold(
    shared: Shared,
    amount: int,
    *,
    limit: int = 1000,
    name: str = "budget",
    blocks: bool = True,
    settled: int = 0,
) -> Hold:
    return Hold(
        key=shared.key(name),
        limit=Money(limit),
        amount=Money(amount),
        blocks=blocks,
        forget_at_ms=FORGET_AT_MS,
        settled=Money(settled),
    )


def totals(answer: Admitted | Refused) -> list[tuple[int, int]]:
    return [(one.spent.micros, one.reserved.micros) for one in answer.totals]


async def test_concurrent_requests_share_what_is_left(shared: Shared) -> None:
    answers: list[Admitted | Refused] = []

    async def send() -> None:
        answers.append(await shared.store.admit(asking(hold(shared, 30))))

    async with anyio.create_task_group() as group:
        for _ in range(200):
            group.start_soon(send)
    assert sum(isinstance(answer, Admitted) for answer in answers) == 33
    refused = next(answer for answer in answers if isinstance(answer, Refused))
    assert (refused.by, refused.wait_ms) == (hold(shared, 30), 0)
    assert refused.totals == (Totals(Money(0), Money(990)),)


async def test_exactly_the_limit_fits(shared: Shared) -> None:
    assert isinstance(await shared.store.admit(asking(hold(shared, 1000))), Admitted)
    assert isinstance(await shared.store.admit(asking(hold(shared, 0))), Admitted)
    assert isinstance(await shared.store.admit(asking(hold(shared, 1))), Refused)


async def test_all_budgets_or_none(shared: Shared) -> None:
    def team(amount: int) -> Hold:
        return hold(shared, amount, name="team", limit=1000)

    def org(amount: int) -> Hold:
        return hold(shared, amount, name="org", limit=100)

    rate = Bucket(key=shared.key("rate"), limit=10, cost=1)
    slot = Slot(key=shared.key("slot"), limit=1)
    refused = await shared.store.admit(asking(rate, slot, team(101), org(101)))
    assert isinstance(refused, Refused)
    assert refused.by == org(101)
    assert totals(refused) == [(0, 0), (0, 0)]
    admitted = await shared.store.admit(asking(rate, slot, team(100), org(100)))
    assert isinstance(admitted, Admitted)
    assert totals(admitted) == [(0, 100), (0, 100)]
    assert admitted.levels[0].remaining == 9


async def test_a_budget_that_only_alerts_counts_and_never_refuses(shared: Shared) -> None:
    for number in range(1, 4):
        answer = await shared.store.admit(asking(hold(shared, 900, blocks=False)))
        assert isinstance(answer, Admitted)
        assert totals(answer) == [(0, 900 * number)]


async def test_a_budget_is_told_before_a_limit_that_passes(shared: Shared) -> None:
    rate = Bucket(key=shared.key("rate"), limit=1, cost=1)
    await shared.store.admit(asking(rate))
    refused = await shared.store.admit(asking(rate, hold(shared, 1001)))
    assert isinstance(refused, Refused)
    assert refused.by == hold(shared, 1001)


async def test_lost_counters_start_from_what_was_settled(shared: Shared) -> None:
    first = await shared.store.admit(asking(hold(shared, 100, settled=600)))
    assert totals(first) == [(600, 100)]
    # Only once: the live counters know more than the settled total.
    second = await shared.store.admit(asking(hold(shared, 100, settled=700)))
    assert totals(second) == [(600, 200)]


async def test_amounts_are_exact_up_to_the_largest_budget(shared: Shared) -> None:
    """A billion dollars in micro-dollars, one short of the limit and then at it."""
    limit = 10**15
    most = hold(shared, limit - 1, limit=limit)
    assert totals(await shared.store.admit(asking(most))) == [(0, limit - 1)]
    assert isinstance(await shared.store.admit(asking(hold(shared, 2, limit=limit))), Refused)
    last = await shared.store.admit(asking(hold(shared, 1, limit=limit)))
    assert totals(last) == [(0, limit)]


async def test_every_key_expires(shared: Shared) -> None:
    await shared.store.admit(asking(hold(shared, 10)))
    keys = [key async for key in shared.client.scan_iter(f"{shared.prefix}:*")]
    assert len(keys) == 3
    for key in keys:
        assert await shared.client.pexpiretime(key) == FORGET_AT_MS
    assert START_MS < FORGET_AT_MS
