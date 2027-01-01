"""A budget that blocks is never overspent, whatever happens to the requests (ADR 0010).

Hypothesis makes up histories of requests against real Redis, in which gateways die, settle
late and settle twice, and looks for one that breaks a promise. The model beside it knows what
each request really cost.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, override

import pytest
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    MultipleResults,
    RuleBasedStateMachine,
    consumes,
    invariant,
    multiple,
    rule,
    run_state_machine_as_test,
)

from tallygate.core.money import Money
from tallygate.limits.asks import Admitted, Ask, Hold, Refused, Settlement
from tallygate.limits.redis_store import RedisStore, connect

from .conftest import Time

if TYPE_CHECKING:
    from collections.abc import Coroutine

pytestmark = pytest.mark.integration

LEASE_MS = 60_000
TEAM = 1000
ORG = 1500
AMOUNTS = st.integers(0, 600)


@dataclass
class Request:
    ask: Ask
    is_admitted: bool
    """One that is not goes on all the same, as if its refusal had been lost."""
    reserved: int
    """For each budget, top-ups included."""
    ends_ms: int
    spent: int | None = None
    """What it was settled at, once it was."""
    was_late: bool = False


@dataclass
class Model:
    """What the budgets must say."""

    requests: list[Request] = field(default_factory=list)

    def of(self, name: str) -> list[Request]:
        return [
            one
            for one in self.requests
            if one.is_admitted and any(hold.key.endswith(name) for hold in one.ask.holds)
        ]

    def spent(self, name: str) -> int:
        return sum(one.spent or 0 for one in self.of(name))

    def reserved(self, name: str, now: int) -> int:
        return sum(one.reserved for one in self.of(name) if one.spent is None and one.ends_ms > now)

    def spent_late(self, name: str) -> int:
        return sum(one.spent or 0 for one in self.of(name) if one.was_late)


class Budgets(RuleBasedStateMachine):
    """Two budgets, of a team and its organisation. Some requests fall only under the second."""

    url = ""
    running = Bundle("running")
    ended = Bundle("ended")

    def __init__(self) -> None:
        super().__init__()
        self.runner = asyncio.Runner()
        self.time = Time()
        self.client = connect(self.url, timeout_seconds=5)
        self.store = RedisStore(self.client, now_ms=self.time)
        self.prefix = f"test:{uuid.uuid4()}"
        self.model = Model()

    def wait[T](self, doing: Coroutine[object, object, T]) -> T:
        return self.runner.run(doing)

    @override
    def teardown(self) -> None:
        self.wait(self.client.aclose())
        self.runner.close()

    def hold(self, name: str, limit: int, amount: int) -> Hold:
        return Hold(
            key=f"{self.prefix}:{name}",
            limit=Money(limit),
            amount=Money(amount),
            blocks=True,
            forget_at_ms=self.time.ms + 40 * 86_400_000,
            settled=Money(0),
        )

    def ask(self, amount: int, *, in_team: bool = True) -> Ask:
        holds: tuple[Hold, ...] = (self.hold("org", ORG, amount),)
        if in_team:
            holds = (self.hold("team", TEAM, amount), *holds)
        return Ask(id=str(uuid.uuid4()), lease_ms=LEASE_MS, buckets=(), slots=(), holds=holds)

    def fits(self, amount: int, holds: tuple[Hold, ...]) -> bool:
        return all(
            self.model.spent(name) + self.model.reserved(name, self.time.ms) + amount
            <= hold.limit.micros
            for hold in holds
            for name in [hold.key.rsplit(":", 1)[1]]
        )

    @rule(
        target=running,
        amounts=st.lists(AMOUNTS, min_size=1, max_size=4),
        in_team=st.booleans(),
    )
    def requests_arrive_together(
        self, amounts: list[int], in_team: bool
    ) -> MultipleResults[Request]:
        """In any order, so which of them are admitted can differ. None may be refused that
        fits after all of them."""
        asks = [self.ask(amount, in_team=in_team) for amount in amounts]

        async def together() -> list[Admitted | Refused]:
            return await asyncio.gather(*(self.store.admit(ask) for ask in asks))

        arrived = [
            Request(ask, isinstance(answer, Admitted), amount, self.time.ms + LEASE_MS)
            for ask, answer, amount in zip(asks, self.wait(together()), amounts, strict=True)
        ]
        self.model.requests += arrived
        for one in arrived:
            assert one.is_admitted or not self.fits(one.reserved, one.ask.holds)
        return multiple(*arrived)

    @rule(request=running, amount=AMOUNTS)
    def it_tries_again(self, request: Request, amount: int) -> None:
        holds = tuple(replace(hold, amount=Money(amount)) for hold in request.ask.holds)
        may = request.is_admitted and request.ends_ms > self.time.ms and self.fits(amount, holds)
        assert self.wait(self.store.top_up(request.ask.id, holds)) is may
        if may:
            request.reserved += amount

    def settle(self, request: Request, spent: int) -> None:
        self.wait(
            self.store.settle(
                Settlement(
                    id=request.ask.id,
                    at_ms=request.ends_ms - LEASE_MS,
                    slots=(),
                    holds=request.ask.holds,
                    spent=Money(spent),
                )
            )
        )

    @rule(target=ended, request=consumes(running), share=st.integers(0, 100))
    def it_ends(self, request: Request, share: int) -> Request:
        """Perhaps after its lease, when its gateway was stuck for a while."""
        request.was_late = request.ends_ms <= self.time.ms
        # A request costs at most what it reserved, which is what makes the promise possible.
        request.spent = request.reserved * share // 100
        self.settle(request, request.spent)
        return request

    @rule(request=ended, spent=AMOUNTS)
    def it_is_settled_again(self, request: Request, spent: int) -> None:
        """The answer to the first time was lost. Nothing may change."""
        self.settle(request, spent)

    @rule(request=consumes(running))
    def its_gateway_dies(self, request: Request) -> None:
        """Nobody settles it. Only the end of its lease gives back what it reserved."""

    @rule(ms=st.sampled_from([1, 1_000, LEASE_MS - 1, LEASE_MS]))
    def time_passes(self, ms: int) -> None:
        self.time.ms += ms

    @invariant()
    def the_books_are_right(self) -> None:
        # Asking for nothing sweeps the leases that have ended, as any request would.
        answer = self.wait(self.store.admit(self.ask(0)))
        for name, limit, total in zip(("team", "org"), (TEAM, ORG), answer.totals, strict=True):
            assert total.spent.micros == self.model.spent(name)
            assert total.reserved.micros == self.model.reserved(name, self.time.ms)
            late = self.model.spent_late(name)
            assert total.spent.micros + total.reserved.micros <= limit + late


def test_no_overspend(redis_url: str) -> None:
    Budgets.url = redis_url
    run_state_machine_as_test(
        Budgets,
        settings=settings(
            max_examples=150,
            stateful_step_count=30,
            deadline=None,
            suppress_health_check=[HealthCheck.too_slow],
        ),
    )
