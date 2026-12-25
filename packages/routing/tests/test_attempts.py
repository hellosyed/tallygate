"""Attempts over a route's targets: when to try again, where, and after how long (ADR 0023)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from tallygate.config.documents import RouteSpec
from tallygate.core.errors import ErrorClass, InvalidRequestError, UpstreamError
from tallygate.providers.adapter import StreamPart
from tallygate.routing.attempts import Attempts, Policy, Timing, commits

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable, Iterator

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
