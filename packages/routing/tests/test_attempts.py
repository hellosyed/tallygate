"""Attempts over a route's targets: when to try again, where, and after how long (ADR 0023)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from tallygate.config.documents import RouteSpec
from tallygate.core.errors import ErrorClass, InvalidRequestError, UpstreamError
from tallygate.providers.adapter import StreamPart
from tallygate.routing.attempts import Attempts, Guards, Policy, Timing, commits
from tallygate.routing.health import Breaker, BreakerRules, BudgetRules, Outcome, RetryBudget

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator

    from pydantic import JsonValue

    from tallygate.providers.http import Timeouts

pytestmark = pytest.mark.anyio

LIMITED = UpstreamError(ErrorClass.RATE_LIMITED, "Slow down.")
BROKEN = UpstreamError(ErrorClass.SERVER_ERROR, "Broken.")
REFUSED = UpstreamError(ErrorClass.BAD_REQUEST, "No.")


@dataclass
class FakeTime:
    """Stands still, except when something sleeps. Draws come from a list."""

    now: float = 100.0
    draws: Iterator[float] = field(default_factory=lambda: iter(()))
    slept: list[float] = field(default_factory=list)

    def timing(self) -> Timing:
        return Timing(monotonic=lambda: self.now, sleep=self._sleep, draw=lambda: next(self.draws))

    async def _sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def policy(**retry: JsonValue) -> Policy:
    spec = RouteSpec.model_validate(
        {
            "targets": [{"deployment": "a"}],
            "retry": {"backoff": {"initialMs": 100, "maxMs": 300, "jitter": "none"}} | retry,
            "timeouts": {"connectMs": 1000, "firstByteMs": 1000, "idleMs": 1000, "totalMs": 10_000},
        }
    )
    return Policy.of(spec)


@dataclass
class Script:
    """What each attempt does, in turn: an error to raise, or an answer."""

    outcomes: Iterator[Exception | str]
    tried: list[tuple[str, float]] = field(default_factory=list)
    """The target and the total timeout of each attempt."""

    async def __call__(self, target: str, timeouts: Timeouts) -> str:
        self.tried.append((target, timeouts.total))
        outcome = next(self.outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return f"{outcome} from {target}"

    @property
    def targets(self) -> list[str]:
        return [target for target, _ in self.tried]


def script(*outcomes: Exception | str) -> Script:
    return Script(iter(outcomes))


def attempts(targets: Iterable[str], chosen: Policy, time: FakeTime) -> Attempts[str]:
    return Attempts(list(targets), chosen, name=str, timing=time.timing())


async def test_the_first_answer_ends_it() -> None:
    time = FakeTime()
    run = script("hello")
    assert await attempts("ab", policy(), time).call(run) == "hello from a"
    assert run.targets == ["a"]
    assert time.slept == []


async def test_a_retryable_failure_moves_to_the_next_target_at_once() -> None:
    time = FakeTime()
    run = script(LIMITED, BROKEN, "hello")
    assert await attempts("abc", policy(), time).call(run) == "hello from c"
    assert run.targets == ["a", "b", "c"]
    assert time.slept == []


async def test_a_failure_not_in_retry_on_ends_it() -> None:
    run = script(REFUSED, "hello")
    with pytest.raises(UpstreamError) as raised:
        await attempts("ab", policy(), FakeTime()).call(run)
    assert raised.value is REFUSED
    assert run.targets == ["a"]

    run = script(LIMITED, "hello")
    with pytest.raises(UpstreamError):
        await attempts("ab", policy(retryOn=["server_error"]), FakeTime()).call(run)
    assert run.targets == ["a"]


async def test_an_error_of_the_gateway_is_not_retried() -> None:
    run = script(InvalidRequestError("This model takes no images."), "hello")
    with pytest.raises(InvalidRequestError):
        await attempts("ab", policy(), FakeTime()).call(run)
    assert run.targets == ["a"]


async def test_a_target_that_refuses_after_a_failure_gives_the_failure() -> None:
    refused = InvalidRequestError("This model takes no images.")
    run = script(LIMITED, refused, "never")
    with pytest.raises(UpstreamError) as raised:
        await attempts("abc", policy(), FakeTime()).call(run)
    assert raised.value is LIMITED
    assert run.targets == ["a", "b"]

    opened = streams(([], LIMITED), ([], refused), ([part(b"never")], None))
    with pytest.raises(UpstreamError) as raised:
        async with attempts("abc", policy(), FakeTime()).stream(opened):
            pytest.fail("no attempt answered")
    assert raised.value is LIMITED


async def test_max_attempts_counts_over_all_targets_and_wraps_around() -> None:
    time = FakeTime()
    run = script(LIMITED, BROKEN, LIMITED, BROKEN, "never")
    with pytest.raises(UpstreamError) as raised:
        await attempts("ab", policy(maxAttempts=4), time).call(run)
    assert raised.value is BROKEN, "the last attempt's error"
    assert run.targets == ["a", "b", "a", "b"]
    assert time.slept == [0.1, 0.1], "each target waits before its second try"


async def test_one_target_backs_off_doubling_up_to_the_maximum() -> None:
    time = FakeTime()
    run = script(BROKEN, BROKEN, BROKEN, BROKEN, "hello")
    assert await attempts("a", policy(maxAttempts=5), time).call(run) == "hello from a"
    assert time.slept == [0.1, 0.2, 0.3, 0.3]


async def test_full_jitter_waits_a_random_part() -> None:
    time = FakeTime(draws=iter([0.5, 0.25]))
    chosen = policy(backoff={"initialMs": 100, "maxMs": 300, "jitter": "full"})
    await attempts("a", chosen, time).call(script(BROKEN, BROKEN, "hello"))
    assert time.slept == [0.05, 0.05]


async def test_retry_after_raises_the_wait_for_that_target_only() -> None:
    time = FakeTime()
    later = UpstreamError(ErrorClass.RATE_LIMITED, "Wait.", retry_after=timedelta(seconds=2))
    run = script(later, BROKEN, "hello")
    assert await attempts("ab", policy(), time).call(run) == "hello from a"
    assert run.targets == ["a", "b", "a"]
    assert time.slept == [2.0]


async def test_a_wait_past_the_deadline_ends_it_without_waiting() -> None:
    time = FakeTime()
    later = UpstreamError(ErrorClass.RATE_LIMITED, "Wait.", retry_after=timedelta(seconds=60))
    run = script(later, "never")
    with pytest.raises(UpstreamError) as raised:
        await attempts("a", policy(), time).call(run)
    assert raised.value is later
    assert time.slept == []


async def test_each_attempt_gets_what_is_left_of_one_deadline() -> None:
    time = FakeTime()

    class Slow(Script):
        async def __call__(self, target: str, timeouts: Timeouts) -> str:
            time.now += 4
            return await super().__call__(target, timeouts)

    run = Slow(iter([BROKEN, BROKEN, BROKEN, "never"]))
    with pytest.raises(UpstreamError) as raised:
        await attempts("abc", policy(maxAttempts=10), time).call(run)
    assert raised.value is BROKEN
    # Started at 100 with 10 s in all. Each attempt takes 4 s, so the third has 2 s left and
    # nothing is left for a fourth.
    assert run.tried == [("a", 10.0), ("b", 6.0), ("c", 2.0)]


# Streams


def part(data: bytes, *, content: bool = True) -> StreamPart:
    return StreamPart(data=data, has_content=content)


ROLE = part(b"role;", content=False)


@dataclass
class Streams:
    """For each attempt in turn: the parts to send, then an error to raise or None."""

    plans: Iterator[tuple[list[StreamPart], Exception | None]]
    tried: list[str] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)

    @asynccontextmanager
    async def __call__(
        self, target: str, timeouts: Timeouts
    ) -> AsyncIterator[AsyncIterator[StreamPart]]:
        del timeouts
        self.tried.append(target)
        parts, error = next(self.plans)

        async def send() -> AsyncIterator[StreamPart]:
            for one in parts:
                yield one
            if error is not None:
                raise error

        try:
            yield send()
        finally:
            self.closed.append(target)


def streams(*plans: tuple[list[StreamPart], Exception | None]) -> Streams:
    return Streams(iter(plans))


async def read(answering: AsyncIterator[StreamPart]) -> bytes:
    return b"".join([one.data async for one in answering])


def test_an_attempt_commits_at_content_or_at_100_parts() -> None:
    assert not commits([ROLE])
    assert commits([ROLE, part(b"hi")])
    assert not commits([ROLE] * 99)
    assert commits([ROLE] * 100)


async def test_a_stream_that_fails_before_content_falls_back() -> None:
    run = streams(([ROLE], LIMITED), ([ROLE, part(b"hi;"), part(b"there;")], None))
    async with attempts("ab", policy(), FakeTime()).stream(run) as answering:
        assert answering.target == "b"
        assert await read(answering.parts) == b"role;hi;there;"
    assert run.tried == ["a", "b"]
    assert run.closed == ["a", "b"], "the failed attempt is closed before the next"


async def test_a_stream_that_fails_after_content_is_not_retried() -> None:
    run = streams(([ROLE, part(b"hi;")], BROKEN), ([part(b"never")], None))
    with pytest.raises(UpstreamError) as raised:
        async with attempts("ab", policy(), FakeTime()).stream(run) as answering:
            await read(answering.parts)
    assert raised.value is BROKEN
    assert run.tried == ["a"]
    assert run.closed == ["a"]


async def test_an_error_of_the_reader_is_not_an_attempt_that_failed() -> None:
    run = streams(([part(b"hi;")], None), ([part(b"never")], None))
    with pytest.raises(UpstreamError):
        async with attempts("ab", policy(), FakeTime()).stream(run):
            raise BROKEN
    assert run.tried == ["a"]


async def test_a_stream_that_ends_without_content_is_an_answer() -> None:
    run = streams(([ROLE], None))
    async with attempts("ab", policy(), FakeTime()).stream(run) as answering:
        assert await read(answering.parts) == b"role;"
    assert run.tried == ["a"]


async def test_a_stream_that_fails_every_time_raises_the_last_error() -> None:
    run = streams(([], LIMITED), ([ROLE], BROKEN))
    with pytest.raises(UpstreamError) as raised:
        async with attempts("ab", policy(maxAttempts=2), FakeTime()).stream(run):
            pytest.fail("no attempt answered")
    assert raised.value is BROKEN
    assert run.closed == ["a", "b"]


# Breakers and the retry budget


@dataclass
class Guarded:
    time: FakeTime
    breakers: dict[str, Breaker]
    budget: RetryBudget

    def attempts(
        self,
        targets: Iterable[str],
        chosen: Policy | None = None,
        *,
        afford: Callable[[], Awaitable[bool]] | None = None,
    ) -> Attempts[str]:
        guards = Guards(breaker=self.breakers.__getitem__, budget=self.budget, afford=afford)
        return Attempts(
            list(targets),
            chosen or policy(),
            name=str,
            timing=self.time.timing(),
            guards=guards,
        )


def guarded(*, retries_per_second: float = 10) -> Guarded:
    time = FakeTime()
    rules = BreakerRules(consecutive_failures=2, open_seconds=30)
    return Guarded(
        time,
        {name: Breaker(rules, lambda: time.now) for name in "abc"},
        RetryBudget(BudgetRules(percent=0, min_per_second=retries_per_second), lambda: time.now),
    )


def open_breaker(breaker: Breaker) -> None:
    for _ in range(2):
        admitted = breaker.admit()
        assert admitted is not None
        admitted.record(Outcome.FAILED)


async def test_an_open_breaker_is_skipped_without_using_an_attempt() -> None:
    state = guarded()
    open_breaker(state.breakers["a"])
    run = script(LIMITED, "hello")
    assert await state.attempts("abc", policy(maxAttempts=2)).call(run) == "hello from c"
    assert run.targets == ["b", "c"]


async def test_when_every_breaker_is_open_it_says_when_to_come_back() -> None:
    state = guarded()
    open_breaker(state.breakers["a"])
    state.time.now += 10
    open_breaker(state.breakers["b"])
    run = script("never")
    with pytest.raises(UpstreamError) as raised:
        await state.attempts("ab").call(run)
    assert raised.value.error_class is ErrorClass.OVERLOADED
    assert raised.value.retry_after == timedelta(seconds=20)

    state.time.now += 25
    state.breakers["a"].admit()  # The probe, out for a while.
    with pytest.raises(UpstreamError) as raised:
        await state.attempts("a").call(script("never"))
    assert raised.value.retry_after == timedelta(seconds=1), "never 0, which means at once"
    assert run.targets == []


async def test_after_a_failure_open_breakers_give_that_failure() -> None:
    state = guarded()
    run = script(BROKEN, BROKEN, "never")
    with pytest.raises(UpstreamError) as raised:
        await state.attempts("a").call(run)
    assert raised.value is BROKEN, "the second failure opened the breaker"
    assert run.targets == ["a", "a"]


async def test_a_retry_needs_the_budget() -> None:
    state = guarded(retries_per_second=0.1)
    run = script(LIMITED, "hello")
    assert await state.attempts("ab").call(run) == "hello from b"
    run = script(BROKEN, "never")
    with pytest.raises(UpstreamError) as raised:
        await state.attempts("bc").call(run)
    assert raised.value is BROKEN, "one retry in 10 seconds is spent"
    assert run.targets == ["b"]


@pytest.mark.parametrize(
    ("error", "counts"),
    [
        (LIMITED, True),
        (BROKEN, True),
        (UpstreamError(ErrorClass.AUTH_ERROR, "Bad key."), True),
        (REFUSED, False),
        (UpstreamError(ErrorClass.CONTEXT_LENGTH, "Too long."), False),
    ],
)
async def test_only_failures_of_the_deployment_count(error: UpstreamError, counts: bool) -> None:
    state = guarded()
    for _ in range(2):
        with pytest.raises(UpstreamError):
            await state.attempts("a", policy(maxAttempts=1)).call(script(error))
    assert state.breakers["a"].admits() is not counts


async def test_a_timeout_at_the_requests_own_deadline_does_not_count() -> None:
    state = guarded()
    timeout = UpstreamError(ErrorClass.TIMEOUT, "Too slow.")

    async def slow(target: str, timeouts: Timeouts) -> str:
        del target
        state.time.now += timeouts.total
        raise timeout

    for _ in range(2):
        with pytest.raises(UpstreamError):
            await state.attempts("a", policy(maxAttempts=1)).call(slow)
    assert state.breakers["a"].admits()


async def test_successes_and_refusals_free_the_probe() -> None:
    state = guarded()
    open_breaker(state.breakers["a"])
    state.time.now += 30
    with pytest.raises(InvalidRequestError):
        await state.attempts("a").call(script(InvalidRequestError("No images.")))
    assert state.breakers["a"].admits(), "the refusal said nothing, so another probe may go"
    assert await state.attempts("a").call(script("hello")) == "hello from a"
    assert state.breakers["a"].admits()
    open_breaker(state.breakers["a"])


async def test_a_stream_that_breaks_after_it_started_counts_as_a_failure() -> None:
    state = guarded()
    for _ in range(2):
        run = streams(([part(b"hi;")], BROKEN))
        with pytest.raises(UpstreamError):
            async with state.attempts("a").stream(run) as answering:
                await read(answering.parts)
    assert not state.breakers["a"].admits()


async def test_a_stream_attempt_that_fails_before_it_starts_counts() -> None:
    state = guarded()
    for _ in range(2):
        with pytest.raises(UpstreamError):
            async with state.attempts("a", policy(maxAttempts=1)).stream(streams(([], BROKEN))):
                pytest.fail("no attempt answered")
    assert not state.breakers["a"].admits()


async def test_a_stream_probe_closes_the_breaker_once_it_answers() -> None:
    state = guarded()
    open_breaker(state.breakers["a"])
    state.time.now += 30
    seen: list[bool] = []

    async def stream_it() -> None:
        run = streams(([part(b"hi;"), part(b"there")], BROKEN))
        async with state.attempts("a").stream(run) as answering:
            seen.append(state.breakers["a"].admits())
            await read(answering.parts)

    with pytest.raises(UpstreamError):
        await stream_it()
    assert seen == [True], "others need not wait for the probe's stream to end"
    # The break after the start counts: one more failure opens it again.
    with pytest.raises(UpstreamError):
        await state.attempts("a", policy(maxAttempts=1)).call(script(BROKEN))
    assert not state.breakers["a"].admits()


async def test_a_retry_that_waited_and_lost_its_target_is_charged_once() -> None:
    state = guarded(retries_per_second=0.2)
    time = state.time
    opened = False

    async def sleep(seconds: float) -> None:
        nonlocal opened
        time.now += seconds
        if not opened:
            # Meanwhile another request fails on a, its second failure in a row.
            opened = True
            admitted = state.breakers["a"].admit()
            assert admitted is not None
            admitted.record(Outcome.FAILED)

    timing = Timing(monotonic=lambda: time.now, sleep=sleep, draw=lambda: 1.0)
    guards = Guards(breaker=state.breakers.__getitem__, budget=state.budget)
    run = script(BROKEN, BROKEN, "hello")
    attempts = Attempts(["a", "b"], policy(maxAttempts=4), name=str, timing=timing, guards=guards)
    # Two retries in 10 seconds: one to b, and one to a, which went to b after a's breaker
    # opened during the wait. Charging that one twice would have refused it.
    assert await attempts.call(run) == "hello from b"
    assert run.targets == ["a", "b", "b"]
    assert not state.budget.retry()


async def test_a_reader_that_stops_says_nothing_about_the_target() -> None:
    state = guarded()
    open_breaker(state.breakers["a"])
    state.time.now += 30
    run = streams(([part(b"hi;"), part(b"there")], None))
    with pytest.raises(ZeroDivisionError):
        async with state.attempts("a").stream(run):
            _ = 1 / 0
    assert state.breakers["a"].admits(), "another probe may go"


def with_total(chosen: Policy, seconds: float) -> Policy:
    return replace(chosen, timeouts=replace(chosen.timeouts, total=seconds))


def ending_at(time: FakeTime, left: float, error: UpstreamError) -> Script:
    """An attempt that fails when `left` of the deadline at 110 is left; then answers."""

    class Late(Script):
        async def __call__(self, target: str, timeouts: Timeouts) -> str:
            if not self.tried:
                time.now = 110 - left
            return await super().__call__(target, timeouts)

    return Late(iter((error, "hello")))


@pytest.mark.parametrize("left", [0.01, 0.005, 0.0])
async def test_no_attempt_starts_in_the_last_moments_of_the_deadline(left: float) -> None:
    # A provider might bill an attempt that is cut off as soon as it starts.
    state = guarded()
    timeout = UpstreamError(ErrorClass.TIMEOUT, "Too slow.")
    run = ending_at(state.time, left, timeout)
    with pytest.raises(UpstreamError) as raised:
        await state.attempts("ab").call(run)
    assert raised.value is timeout
    assert run.targets == ["a"]
    assert state.breakers["b"].admits()
    assert state.budget.retry(), "no retry was spent on b"


async def test_an_attempt_starts_with_a_little_more_time() -> None:
    state = guarded()
    run = ending_at(state.time, 0.02, LIMITED)
    assert await state.attempts("ab").call(run) == "hello from b"
    assert run.targets == ["a", "b"]
    assert run.tried[1][1] == pytest.approx(0.02)


async def test_a_wait_that_ends_late_starts_nothing() -> None:
    state = guarded(retries_per_second=0.1)
    time = state.time

    async def late(seconds: float) -> None:
        time.now += seconds + 10  # A machine that stalls during the wait.

    timing = Timing(monotonic=lambda: time.now, sleep=late, draw=lambda: 1.0)
    guards = Guards(breaker=state.breakers.__getitem__, budget=state.budget)
    run = script(LIMITED, "never")
    # One target, so the second attempt is to the same one, after a wait.
    attempts = Attempts(["a"], policy(), name=str, timing=timing, guards=guards)
    with pytest.raises(UpstreamError) as raised:
        await attempts.call(run)
    assert raised.value is LIMITED
    assert run.targets == ["a"]
    assert state.budget.retry(), "the retry that never started was not spent"


@pytest.mark.parametrize("total", [0.001, 0.01])
async def test_a_caller_in_too_much_of_a_hurry_gets_a_timeout(total: float) -> None:
    state = guarded()
    open_breaker(state.breakers["a"])
    state.time.now += 30
    run = script("never")
    stream_run = streams(([part(b"never")], None))
    with pytest.raises(UpstreamError) as raised:
        await state.attempts("a", with_total(policy(), total)).call(run)
    assert raised.value.error_class is ErrorClass.TIMEOUT
    with pytest.raises(UpstreamError) as raised:
        async with state.attempts("a", with_total(policy(), total)).stream(stream_run):
            pytest.fail("no attempt starts")
    assert raised.value.error_class is ErrorClass.TIMEOUT
    assert run.tried == []
    assert state.breakers["a"].admit() is not None, "the probe was not taken"


# What the request may cost


@dataclass
class Purse:
    """Agrees to so many retries."""

    retries: int
    time: FakeTime | None = None
    takes: float = 0.0
    asked: int = 0

    async def __call__(self) -> bool:
        self.asked += 1
        if self.time is not None:
            self.time.now += self.takes
        return self.asked <= self.retries


async def test_each_retry_is_paid_for_once() -> None:
    state, purse = guarded(), Purse(5)
    run = script(LIMITED, BROKEN, "hello")
    assert await state.attempts("abc", afford=purse).call(run) == "hello from c"
    assert purse.asked == 2


async def test_no_retry_that_cannot_be_paid_for() -> None:
    state, purse = guarded(retries_per_second=0.1), Purse(0)
    run = script(LIMITED, "never")
    with pytest.raises(UpstreamError) as raised:
        await state.attempts("ab", afford=purse).call(run)
    assert raised.value is LIMITED
    assert run.targets == ["a"]
    assert state.breakers["b"].admits()
    assert state.budget.retry(), "the retry that never started was not spent"


async def test_paying_can_take_the_rest_of_the_time() -> None:
    state = guarded()
    run = script(LIMITED, "never")
    with pytest.raises(UpstreamError) as raised:
        await state.attempts("ab", afford=Purse(1, state.time, takes=10)).call(run)
    assert raised.value is LIMITED
    assert run.targets == ["a"]


async def test_a_probe_taken_during_the_wait_is_not_paid_for_again() -> None:
    state, purse = guarded(), Purse(5)
    time = state.time

    async def sleep(seconds: float) -> None:
        time.now += seconds
        if state.breakers["a"].admits():
            for _ in range(2):
                admitted = state.breakers["a"].admit()
                if admitted is not None:
                    admitted.record(Outcome.FAILED)

    timing = Timing(monotonic=lambda: time.now, sleep=sleep, draw=lambda: 1.0)
    guards = Guards(breaker=state.breakers.__getitem__, budget=state.budget, afford=purse)
    run = script(BROKEN, BROKEN, "hello")
    attempts = Attempts(["a", "b"], policy(maxAttempts=4), name=str, timing=timing, guards=guards)
    assert await attempts.call(run) == "hello from b"
    assert purse.asked == 2
