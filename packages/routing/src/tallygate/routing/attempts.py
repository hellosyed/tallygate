"""Attempts over a route's targets: when to try again, where, and after how long (ADR 0023).

The targets come in the order to try them. Attempts go through them and start again at the
first after the last, until one answers, a failure is not worth another attempt, or the
attempts, the time or the wait run out. A stream is committed once it has content for the
caller, and is never retried after that.
"""

from __future__ import annotations

import asyncio
import random
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING

from tallygate.core.errors import ErrorClass, GatewayError, InvalidRequestError, UpstreamError
from tallygate.providers.http import Timeouts
from tallygate.routing.health import Outcome

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Sequence
    from contextlib import AbstractAsyncContextManager

    from tallygate.config.documents import RouteSpec
    from tallygate.providers.adapter import StreamPart
    from tallygate.routing.health import Breaker, Pass, RetryBudget

MAX_HELD = 100
"""The most parts of a stream held back while none has content."""


def commits(held: Sequence[StreamPart]) -> bool:
    """Whether a stream that has sent these parts so far must now go to the caller.

    After this, a failure can no longer become another attempt or a proper error response.
    """
    return bool(held) and (held[-1].has_content or len(held) >= MAX_HELD)


@dataclass(frozen=True, slots=True, kw_only=True)
class Policy:
    """A route's retries and timeouts, in seconds."""

    max_attempts: int
    retry_on: frozenset[ErrorClass]
    first_wait: float
    longest_wait: float
    jitter: bool
    timeouts: Timeouts
    """`total` is for the whole request, every attempt and wait included."""

    @classmethod
    def of(cls, spec: RouteSpec) -> Policy:
        retry, timeouts = spec.retry, spec.timeouts
        return cls(
            max_attempts=retry.max_attempts,
            retry_on=frozenset(retry.retry_on),
            first_wait=retry.backoff.initial_ms / 1000,
            longest_wait=retry.backoff.max_ms / 1000,
            jitter=retry.backoff.jitter == "full",
            timeouts=Timeouts(
                connect=timeouts.connect_ms / 1000,
                first_byte=timeouts.first_byte_ms / 1000,
                idle=timeouts.idle_ms / 1000,
                total=timeouts.total_ms / 1000,
            ),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class Timing:
    """The time, waiting and chance, so that tests can choose them."""

    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    draw: Callable[[], float] = random.random
    """From 0 up to 1."""


@dataclass(frozen=True, slots=True)
class Answering[T]:
    """The stream that will go to the caller, and the target it is from."""

    target: T
    parts: AsyncIterator[StreamPart]


@dataclass(frozen=True, slots=True)
class Guards[T]:
    """What can keep an attempt from being made: the breakers of the targets, the retry budget
    of the route (ADR 0023), and what the request may cost (ADR 0010)."""

    breaker: Callable[[T], Breaker]
    budget: RetryBudget
    afford: Callable[[], Awaitable[bool]] | None = None
    """Asked once before each retry. If it says no, there is none: earlier attempts may have
    cost all that the request was allowed to."""


class Attempts[T]:
    """The attempts of one request. `name` tells targets apart, for waits and logs."""

    def __init__(
        self,
        targets: Sequence[T],
        policy: Policy,
        *,
        name: Callable[[T], str],
        timing: Timing | None = None,
        guards: Guards[T] | None = None,
    ) -> None:
        if not targets:
            raise ValueError("there must be a target to attempt")
        self._targets = targets
        self._policy = policy
        self._name = name
        self._timing = timing or Timing()
        self._guards = guards

    async def call[R](self, attempt: Callable[[T, Timeouts], Awaitable[R]]) -> R:
        """The first answer that an attempt gives."""
        turns = self._turns()
        while True:
            target, timeouts, admitted = await turns.next()
            outcome = Outcome.NEITHER
            try:
                answer = await attempt(target, timeouts)
                outcome = Outcome.SUCCEEDED
            except UpstreamError as error:
                outcome = turns.judge(error)
                turns.failed(target, error)
            except InvalidRequestError as error:
                raise turns.instead_of(error) from None
            else:
                return answer
            finally:
                _record(admitted, outcome)

    @asynccontextmanager
    async def stream(
        self,
        attempt: Callable[[T, Timeouts], AbstractAsyncContextManager[AsyncIterator[StreamPart]]],
    ) -> AsyncGenerator[Answering[T]]:
        """The first stream that commits, from its start. It stays open until the block ends.

        A committed attempt's outcome is known when it ends: a success if it finishes, a
        failure if it breaks, and neither if the caller stops reading.
        """
        turns = self._turns()
        admitted: Pass | None = None
        async with AsyncExitStack() as kept:
            while True:
                target, timeouts, admitted = await turns.next()
                outcome: Outcome | None = Outcome.NEITHER
                try:
                    # A failure leaves through the attempt's own block, which is where the
                    # client turns its timeouts into errors.
                    async with AsyncExitStack() as opened:
                        parts = aiter(await opened.enter_async_context(attempt(target, timeouts)))
                        held, ended = await _until_committed(parts)
                        kept.push_async_exit(opened.pop_all())
                    outcome = Outcome.SUCCEEDED if ended else None
                except UpstreamError as error:
                    outcome = turns.judge(error)
                    turns.failed(target, error)
                    continue
                except InvalidRequestError as error:
                    raise turns.instead_of(error) from None
                finally:
                    if outcome is not None:
                        _record(admitted, outcome)
                break
            if ended:
                yield Answering(target, _then(held, None))
                return
            # Outside the `try`: a failure from here on is the caller's, or after the commit.
            if admitted is not None:
                admitted = admitted.committed()
            result = _Result()
            try:
                yield Answering(target, _then(held, turns.watched(parts, result)))
            finally:
                _record(admitted, result.outcome)

    def _turns(self) -> _Turns[T]:
        return _Turns(self._targets, self._policy, self._name, self._timing, self._guards)


class _Turns[T]:
    """Which target is next, and the wait before it."""

    def __init__(
        self,
        targets: Sequence[T],
        policy: Policy,
        name: Callable[[T], str],
        timing: Timing,
        guards: Guards[T] | None,
    ) -> None:
        self._targets = targets
        self._policy = policy
        self._name = name
        self._timing = timing
        self._guards = guards
        self._afford = None if guards is None else guards.afford
        self._deadline = self._timing.monotonic() + self._policy.timeouts.total
        self._count = 0
        self._paid_for = 0
        """How many retries `afford` has agreed to."""
        self._position = 0
        self._tries: dict[str, int] = {}
        self._ready_at: dict[str, float] = {}
        self._last: UpstreamError | None = None
        if guards is not None:
            guards.budget.request()

    async def next(self) -> tuple[T, Timeouts, Pass | None]:
        """The next target, its timeouts and its breaker's pass. Raises the last error when
        none is left.

        An attempt starts only with more than `_DEADLINE_SLACK` of the deadline left: one
        with less could reach the provider, which may bill it, and be cut off at once. Only an
        attempt that starts takes a breaker's probe and, after the first, a retry.
        """
        while True:
            index = self._next_admitted()
            target = self._targets[index]
            wait = self._wait(self._name(target)) if self._count else 0.0
            if self._count >= self._policy.max_attempts or self._out_of_time(wait):
                raise self._stop()
            if self._count and self._guards is not None and not self._guards.budget.allows():
                raise self._stop()
            if self._count > self._paid_for and self._afford is not None:
                if not await self._afford():
                    raise self._stop()
                self._paid_for = self._count
                if self._out_of_time(wait):
                    raise self._stop()
            if wait > 0:
                await self._timing.sleep(wait)
                # A sleep can end late.
                if self._out_of_time():
                    raise self._stop()
            if self._guards is None:
                admitted = None
                break
            # Another request may have taken the probe while this one waited.
            admitted = self._guards.breaker(target).admit()
            if admitted is None:
                continue
            # Another request may have spent the last retry meanwhile, too.
            if self._count and not self._guards.budget.retry():
                admitted.record(Outcome.NEITHER)
                raise self._stop()
            break
        self._count += 1
        self._position = index + 1
        left = self._deadline - self._timing.monotonic()
        return target, replace(self._policy.timeouts, total=left), admitted

    def _out_of_time(self, wait: float = 0.0) -> bool:
        return self._timing.monotonic() + wait >= self._deadline - _DEADLINE_SLACK

    def failed(self, target: T, error: UpstreamError) -> None:
        """Raises the error if it is not worth another attempt."""
        if error.error_class not in self._policy.retry_on:
            raise error
        self._last = error
        name = self._name(target)
        self._tries[name] = self._tries.get(name, 0) + 1
        if error.retry_after is not None:
            self._ready_at[name] = self._timing.monotonic() + error.retry_after / _SECOND

    def judge(self, error: UpstreamError) -> Outcome:
        """What a failure says about the deployment."""
        if error.error_class not in BREAKER_FAILURES:
            return Outcome.NEITHER
        # A timeout at the request's own deadline is the request's: the deployment may have
        # had less time than its own timeouts give it.
        out_of_time = self._timing.monotonic() >= self._deadline - _DEADLINE_SLACK
        if error.error_class is ErrorClass.TIMEOUT and out_of_time:
            return Outcome.NEITHER
        return Outcome.FAILED

    async def watched(
        self, parts: AsyncIterator[StreamPart], result: _Result
    ) -> AsyncIterator[StreamPart]:
        """The rest of a committed stream, noting how it ended."""
        try:
            async for one in parts:
                yield one
        except UpstreamError as error:
            result.outcome = self.judge(error)
            raise
        result.outcome = Outcome.SUCCEEDED

    def instead_of(self, refusal: InvalidRequestError) -> GatewayError:
        """What to raise when a target refuses the request.

        After an earlier failure, that failure: the caller chose the route, not this target,
        and can retry the failure but not fix the refusal.
        """
        return self._last or refusal

    def _next_admitted(self) -> int:
        """The index of the next target whose breaker lets an attempt through."""
        count = len(self._targets)
        for step in range(count):
            index = (self._position + step) % count
            if self._guards is None or self._guards.breaker(self._targets[index]).admits():
                return index
        raise self._every_breaker_open()

    def _every_breaker_open(self) -> UpstreamError:
        if self._last is not None:
            return self._last
        if self._guards is None:
            raise RuntimeError("only breakers turn targets away")
        ready = min(self._guards.breaker(target).ready_at for target in self._targets)
        # At least a second: a probe may be out, and slow to answer.
        wait = max(1.0, ready - self._timing.monotonic())
        return UpstreamError(
            ErrorClass.OVERLOADED,
            "Every deployment of this model is failing. Try again later.",
            retry_after=timedelta(seconds=wait),
        )

    def _wait(self, name: str) -> float:
        tries = self._tries.get(name, 0)
        if not tries:
            return 0.0
        policy = self._policy
        wait = min(policy.longest_wait, policy.first_wait * 2 ** (tries - 1))
        if policy.jitter:
            wait *= self._timing.draw()
        until_ready = self._ready_at.get(name, 0.0) - self._timing.monotonic()
        return max(wait, until_ready)

    def _stop(self) -> UpstreamError:
        """The last attempt's error. Without one, the request ran out of time first."""
        if self._last is None:
            return UpstreamError(
                ErrorClass.TIMEOUT, "The request's timeout ended before a provider was asked."
            )
        return self._last


def _record(admitted: Pass | None, outcome: Outcome) -> None:
    if admitted is not None:
        admitted.record(outcome)


@dataclass(slots=True)
class _Result:
    outcome: Outcome = Outcome.NEITHER


BREAKER_FAILURES = frozenset(
    {
        ErrorClass.RATE_LIMITED,
        ErrorClass.OVERLOADED,
        ErrorClass.TIMEOUT,
        ErrorClass.SERVER_ERROR,
        ErrorClass.AUTH_ERROR,
    }
)
"""Failures that count against a deployment. The others say something about the request."""
_DEADLINE_SLACK = 0.01
_SECOND = timedelta(seconds=1)


async def _until_committed(parts: AsyncIterator[StreamPart]) -> tuple[list[StreamPart], bool]:
    """The parts up to the commit, and whether the stream ended before it."""
    held: list[StreamPart] = []
    async for one in parts:
        held.append(one)
        if commits(held):
            return held, False
    return held, True


async def _then(
    held: list[StreamPart], rest: AsyncIterator[StreamPart] | None
) -> AsyncIterator[StreamPart]:
    for one in held:
        yield one
    if rest is not None:
        async for one in rest:
            yield one
