"""Admits requests against their limits and budgets, with Redis or without (ADR 0010, 0012)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from redis.exceptions import RedisError

from tallygate.core.errors import (
    BudgetExceededError,
    GatewayError,
    LimitsUnavailableError,
    RateLimitedError,
)
from tallygate.core.money import Money
from tallygate.core.periods import period_of
from tallygate.limits.asks import (
    Admitted,
    Ask,
    Bucket,
    Correction,
    Hold,
    Refused,
    Settlement,
    Slot,
)
from tallygate.limits.memory_store import MemoryStore

if TYPE_CHECKING:
    from collections.abc import Awaitable, Iterator, Mapping
    from uuid import UUID

    from tallygate.config.budget_state import BudgetState
    from tallygate.config.documents import BudgetSpec, RateLimitSpec
    from tallygate.config.snapshot import Entry
    from tallygate.core.clock import Clock
    from tallygate.core.periods import Period
    from tallygate.limits.asks import Level, LimitStore
    from tallygate.limits.rules import Applying

logger = logging.getLogger(__name__)

_FAILURES = (RedisError, OSError, TimeoutError)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MILLISECOND = timedelta(milliseconds=1)
_KEPT_AFTER_PERIOD = timedelta(days=2)
"""How long a period's counters stay for requests that end after it."""
_HEADERS = {"requests": "requests", "input": "input-tokens", "output": "output-tokens"}
"""What each kind of bucket is called in the headers."""
_UNITS = {"requests": "requests", "input": "input tokens", "output": "output tokens"}


@dataclass(frozen=True, slots=True, kw_only=True)
class Patience:
    """How long to wait for Redis, in seconds."""

    answer: float = 0.25
    """For one answer. After that the gateway counts by itself."""
    again: float = 1.0
    """After a failure, until one request asks again."""
    settling: tuple[float, ...] = (0.25, 0.5, 1.0, 2.0)
    """The waits before a settlement is tried again."""
    closing: float = 5.0
    """For settlements in progress when the gateway stops."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Need:
    """The most that a request can use."""

    input_tokens: int
    output_tokens: int
    cost: Money


class Limiter:
    """`redis` is the shared store, or `None` for a gateway without one."""

    def __init__(
        self,
        redis: LimitStore | None,
        clock: Clock,
        *,
        lease_grace: float = 60.0,
        patience: Patience | None = None,
    ) -> None:
        self._redis = redis
        self._clock = clock
        self._lease_grace = lease_grace
        self._patience = patience or Patience()
        self._memory = MemoryStore(self._now_ms)
        self._settled: Mapping[tuple[UUID, datetime], Money] = {}
        self._seen: dict[UUID, tuple[str, Money]] = {}
        """What each budget had spent when Redis last told, by the key of its period."""
        self._ask_again_at: float | None = None
        """When Redis fails, the time from which it can be asked again."""
        self._settling: set[asyncio.Task[None]] = set()

    def know_settled(self, state: BudgetState) -> None:
        """What budgets start from if their counters are lost."""
        self._settled = {
            (one.budget, one.period_start): Money(one.spent_micros) for one in state.totals
        }

    async def admit(
        self, request_id: str, applying: Applying, need: Need, *, longest: float
    ) -> Grant:
        """Take what a request needs from every limit it falls under, or raise a `GatewayError`.

        `longest` is how many seconds the request can take. Whoever gets the grant has to end
        it, whatever happens to the request.
        """
        asked = self._asked(request_id, applying, need, longest)
        in_doubt = False
        if self._redis is not None and self._may_ask():
            try:
                answer = await self._timed(self._redis.admit(asked.ask))
            except _FAILURES as error:
                self._failed(error)
                in_doubt = True
            except asyncio.CancelledError:
                self._settle(self._redis, asked.release(self._now_ms()))
                raise
            else:
                self._worked()
                self._remember(applying, asked, answer)
                return Grant(self, self._redis, asked, _admitted(asked, answer))
        if asked.fails_closed:
            if in_doubt and self._redis is not None:
                self._settle(self._redis, asked.release(self._now_ms()))
            raise LimitsUnavailableError(
                "The limits of this request cannot be checked right now.",
                retry_after=timedelta(seconds=max(1.0, self._patience.again)),
            )
        local = replace(asked, ask=replace(asked.ask, holds=tuple(self._local(applying, asked))))
        try:
            admitted = _admitted(local, await self._memory.admit(local.ask))
        except GatewayError:
            if in_doubt and self._redis is not None:
                self._settle(self._redis, asked.release(self._now_ms()))
            raise
        return Grant(self, self._memory, local, admitted, in_doubt=in_doubt)

    async def aclose(self) -> None:
        """Wait for what is still being settled, but not for long."""
        if self._settling:
            _, late = await asyncio.wait(self._settling, timeout=self._patience.closing)
            for task in late:
                task.cancel()

    async def top_up(self, store: LimitStore, asked: Asked) -> bool:
        """Reserve the cost once more. Without Redis, `fail_open` budgets let it pass."""
        if store is self._memory:
            return await store.top_up(asked.ask.id, asked.ask.holds)
        if self._may_ask():
            try:
                fits = await self._timed(store.top_up(asked.ask.id, asked.ask.holds))
            except _FAILURES as error:
                self._failed(error)
            else:
                self._worked()
                return fits
        return not asked.fails_closed

    async def end(self, store: LimitStore, settlement: Settlement, *, in_doubt: bool) -> None:
        if store is self._memory:
            await store.settle(settlement)
        if self._redis is not None and (in_doubt or store is self._redis):
            # Buckets are not corrected if the answer with their levels never came.
            told = replace(settlement, corrections=()) if in_doubt else settlement
            self._settle(self._redis, told)

    def _settle(self, store: LimitStore, settlement: Settlement) -> None:
        """In the background: neither the caller nor a caller that left should wait for it."""
        task = asyncio.create_task(self._settle_until_done(store, settlement))
        self._settling.add(task)
        task.add_done_callback(self._settling.discard)

    async def _settle_until_done(self, store: LimitStore, settlement: Settlement) -> None:
        for wait in (*self._patience.settling, None):
            try:
                await store.settle(settlement)
            except _FAILURES as error:
                self._failed(error)
                if wait is not None:
                    await asyncio.sleep(wait)
            else:
                self._worked()
                return
        logger.warning(
            "request %s could not be settled: its cost of %s micro-dollars is not counted",
            settlement.id,
            settlement.spent.micros,
        )

    async def _timed[Answer](self, asking: Awaitable[Answer]) -> Answer:
        async with asyncio.timeout(self._patience.answer):
            return await asking

    def _may_ask(self) -> bool:
        if self._ask_again_at is None:
            return True
        now = self._clock.monotonic()
        if now < self._ask_again_at:
            return False
        # Only this request tries. The others go on without until it has an answer.
        self._ask_again_at = now + self._patience.again
        return True

    def _failed(self, error: Exception) -> None:
        if self._ask_again_at is None:
            logger.warning(
                "Redis cannot be used, counting limits in this process: %s", type(error).__name__
            )
        self._ask_again_at = self._clock.monotonic() + self._patience.again

    def _worked(self) -> None:
        if self._ask_again_at is not None:
            logger.info("Redis answers again")
        self._ask_again_at = None

    def _now_ms(self) -> int:
        return _ms(self._clock.now())

    def _asked(self, request_id: str, applying: Applying, need: Need, longest: float) -> Asked:
        now = self._clock.now()
        names: dict[str, _Named] = {}
        buckets: list[Bucket] = []
        slots: list[Slot] = []
        holds: list[Hold] = []
        for limit in applying.rate_limits:
            for kind, bucket in _buckets(limit, need):
                names[bucket.key] = _Named(limit.name, kind)
                buckets.append(bucket)
            if limit.spec.max_concurrent is not None:
                slot = Slot(key=f"tallygate:cc:{limit.id}", limit=limit.spec.max_concurrent)
                names[slot.key] = _Named(limit.name)
                slots.append(slot)
        for budget in applying.budgets:
            period = period_of(budget.spec.period, budget.spec.timezone, now)
            settled = self._settled.get((budget.id, period.start), Money(0))
            hold = _hold(budget, period, need.cost, settled)
            names[hold.key] = _Named(budget.name, period=period)
            holds.append(hold)
        return Asked(
            Ask(
                id=request_id,
                lease_ms=round((longest + self._lease_grace) * 1000),
                buckets=tuple(buckets),
                slots=tuple(slots),
                holds=tuple(holds),
            ),
            names,
            fails_closed=_fails_closed(applying),
        )

    def _remember(self, applying: Applying, asked: Asked, answer: Admitted | Refused) -> None:
        for budget, hold, total in zip(
            applying.budgets, asked.ask.holds, answer.totals, strict=True
        ):
            self._seen[budget.id] = (hold.key, total.spent)

    def _local(self, applying: Applying, asked: Asked) -> Iterator[Hold]:
        """The same budgets, starting from what Redis last told if that is more."""
        for budget, hold in zip(applying.budgets, asked.ask.holds, strict=True):
            key, spent = self._seen.get(budget.id, ("", Money(0)))
            yield replace(hold, settled=max(hold.settled, spent)) if key == hold.key else hold


@dataclass(frozen=True, slots=True)
class _Named:
    """What to call a limit in an answer."""

    name: str
    kind: str = ""
    period: Period | None = None


@dataclass(frozen=True, slots=True)
class Asked:
    """What a request asks for, with the names of the limits it asks."""

    ask: Ask
    names: Mapping[str, _Named]
    fails_closed: bool

    def release(self, at_ms: int) -> Settlement:
        return Settlement(
            id=self.ask.id,
            at_ms=at_ms,
            slots=self.ask.slots,
            holds=self.ask.holds,
            spent=Money(0),
        )


@dataclass(slots=True)
class Grant:
    """An admitted request. It holds what it took until `end`."""

    _limiter: Limiter
    _store: LimitStore
    _asked: Asked
    _admitted: Admitted
    in_doubt: bool = False
    """Redis may hold a reservation as well, although its answer never came."""
    headers: dict[str, str] = field(init=False)
    """How much is left of the rate limits."""

    def __post_init__(self) -> None:
        self.headers = _headers(self._asked, self._admitted.levels)

    async def top_up(self) -> bool:
        """Reserve the cost once more, for another attempt. False if a budget has no room."""
        if not self._asked.ask.holds:
            return True
        return await self._limiter.top_up(self._store, self._asked)

    async def end(self, *, spent: Money, input_tokens: int, output_tokens: int) -> None:
        """Count what the request really used. It does not wait for Redis."""
        used = {"input": input_tokens, "output": output_tokens}
        ask = self._asked.ask
        await self._limiter.end(
            self._store,
            Settlement(
                id=ask.id,
                at_ms=self._admitted.at_ms,
                slots=ask.slots,
                holds=ask.holds,
                spent=spent,
                corrections=tuple(
                    Correction(bucket=bucket, used=used[kind], taken=level.taken)
                    for bucket, level in zip(ask.buckets, self._admitted.levels, strict=True)
                    if (kind := self._asked.names[bucket.key].kind) in used
                    and used[kind] != bucket.cost
                ),
            ),
            in_doubt=self.in_doubt,
        )


def _admitted(asked: Asked, answer: Admitted | Refused) -> Admitted:
    if isinstance(answer, Admitted):
        return answer
    by = answer.by
    named = asked.names[by.key]
    headers = _headers(asked, answer.levels)
    if isinstance(by, Hold):
        total = answer.totals[asked.ask.holds.index(by)]
        left = max(Money(0), by.limit - total.spent - total.reserved)
        until = "" if named.period is None else f" It starts again at {named.period.end:%FT%TZ}."
        raise BudgetExceededError(
            f"The budget '{named.name}' has {_dollars(left)} left, and this request could cost "
            f"up to {_dollars(by.amount)}.{until} A lower output limit makes a request cost less.",
            headers=headers,
        )
    what = (
        f"{by.limit} requests at the same time"
        if isinstance(by, Slot)
        else f"{by.limit} {_UNITS[named.kind]} per minute"
    )
    raise RateLimitedError(
        f"The rate limit '{named.name}' allows {what}.",
        retry_after=timedelta(milliseconds=answer.wait_ms),
        headers=headers,
    )


def _headers(asked: Asked, levels: tuple[Level, ...]) -> dict[str, str]:
    """For each kind of limit, the one with the least left."""
    tightest: dict[str, tuple[Bucket, Level]] = {}
    for bucket, level in zip(asked.ask.buckets, levels, strict=True):
        kind = asked.names[bucket.key].kind
        if kind not in tightest or level.remaining < tightest[kind][1].remaining:
            tightest[kind] = (bucket, level)
    headers: dict[str, str] = {}
    for kind, (bucket, level) in tightest.items():
        name = _HEADERS[kind]
        headers[f"x-ratelimit-limit-{name}"] = str(bucket.limit)
        headers[f"x-ratelimit-remaining-{name}"] = str(level.remaining)
        headers[f"x-ratelimit-reset-{name}"] = f"{level.reset_ms / 1000:g}s"
    return headers


def _buckets(limit: Entry[RateLimitSpec], need: Need) -> Iterator[tuple[str, Bucket]]:
    spec = limit.spec
    for kind, per_minute, cost in (
        ("requests", spec.requests_per_minute, 1),
        ("input", spec.input_tokens_per_minute, need.input_tokens),
        ("output", spec.output_tokens_per_minute, need.output_tokens),
    ):
        if per_minute is not None:
            key = f"tallygate:rl:{limit.id}:{kind}"
            yield kind, Bucket(key=key, limit=per_minute, cost=cost)


def _hold(budget: Entry[BudgetSpec], period: Period, cost: Money, settled: Money) -> Hold:
    return Hold(
        key=f"tallygate:bud:{budget.id}:{int(period.start.timestamp())}",
        limit=budget.spec.limit_usd,
        amount=cost,
        blocks=budget.spec.action == "block",
        forget_at_ms=_ms(period.end + _KEPT_AFTER_PERIOD),
        settled=settled,
    )


def _fails_closed(applying: Applying) -> bool:
    return any(one.spec.on_store_failure == "fail_closed" for one in applying.rate_limits) or any(
        one.spec.on_store_failure == "fail_closed" and one.spec.action == "block"
        for one in applying.budgets
    )


def _ms(moment: datetime) -> int:
    return (moment - _EPOCH) // _MILLISECOND


def _dollars(amount: Money) -> str:
    return f"${amount.usd:f}"
