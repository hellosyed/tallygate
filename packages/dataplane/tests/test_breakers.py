"""Circuit breakers and retry budgets in a gateway of their own (ADR 0023)."""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING

import httpx2
import pytest

from tallygate.core.clock import SystemClock
from tallygate.dataplane.app import TIMEOUT_MS
from tallygate.dataplane.runtime import build_runtime
from tallygate.routing.health import BreakerRules, BudgetRules, Health
from tallygate.testing.fake_provider.app import FakeProvider
from tallygate.testing.server import Slot, running

from .conftest import SECRETS, dataplane
from .test_api import CHAT, chat, error

if TYPE_CHECKING:
    from collections.abc import Iterator

    from starlette.types import Message, Receive, Scope, Send

    from tallygate.config.snapshot import Snapshot

FLAKY = "fake/tokens=2"
FINE = "fake/tokens=5"


class Flaky:
    """The fake provider, except that the flaky deployment fails while `failing` is set."""

    def __init__(self) -> None:
        self.provider = FakeProvider()
        self.failing = True

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.provider(scope, receive, send)
            return
        messages: list[Message] = []
        while not messages or messages[-1].get("more_body"):
            messages.append(await receive())
        body = b"".join(message.get("body", b"") for message in messages)
        if self.failing and body and json.loads(body).get("model") == FLAKY:
            self.provider.stats.models[FLAKY] = self.provider.stats.models.get(FLAKY, 0) + 1
            headers = [(b"content-type", b"application/json")]
            await send({"type": "http.response.start", "status": 500, "headers": headers})
            await send({"type": "http.response.body", "body": b'{"error": {"message": "x"}}'})
            return

        async def replay() -> Message:
            return messages.pop(0) if messages else await receive()

        await self.provider(scope, replay, send)


@contextmanager
def gateway(
    snapshot: Snapshot, breakers: BreakerRules, budgets: BudgetRules
) -> Iterator[httpx2.Client]:
    clock = SystemClock()
    health = Health(breakers, budgets, clock.monotonic)
    runtime = build_runtime(snapshot, SECRETS.keyring, clock)
    with (
        running(dataplane(runtime, health=health)) as url,
        httpx2.Client(base_url=url, trust_env=False) as client,
    ):
        yield client


NO_LIMIT = BudgetRules(min_per_second=10**6)
NEVER_OPENS = BreakerRules(consecutive_failures=10**6, min_attempts=10**6)


def test_a_breaker_opens_and_lets_one_probe_through_later(
    snapshot: Snapshot, upstream: tuple[Slot, str]
) -> None:
    flaky = Flaky()
    upstream[0].app = flaky
    models = flaky.provider.stats.models
    # Long enough to send three requests while it is open, even on a slow machine.
    rules = BreakerRules(consecutive_failures=2, open_seconds=1.5)
    with gateway(snapshot, rules, NO_LIMIT) as client:
        for _ in range(2):
            assert client.post(CHAT, json=chat("flaky-first")).status_code == 200
        assert models == {FLAKY: 2, FINE: 2}
        # Open: the flaky deployment is skipped, and that costs no attempt.
        for _ in range(3):
            assert client.post(CHAT, json=chat("flaky-first")).status_code == 200
        assert models == {FLAKY: 2, FINE: 5}
        # After a while one probe goes; it fails, so the breaker opens again.
        time.sleep(1.6)
        assert client.post(CHAT, json=chat("flaky-first")).status_code == 200
        assert client.post(CHAT, json=chat("flaky-first")).status_code == 200
        assert models == {FLAKY: 3, FINE: 7}
        # The deployment recovers, and the next probe closes the breaker.
        flaky.failing = False
        time.sleep(1.6)
        for _ in range(3):
            assert client.post(CHAT, json=chat("flaky-first")).status_code == 200
        assert models == {FLAKY: 6, FINE: 7}


def test_when_every_breaker_is_open_the_caller_is_told_when_to_return(
    snapshot: Snapshot, upstream: tuple[Slot, str]
) -> None:
    provider = FakeProvider()
    upstream[0].app = provider
    rules = BreakerRules(consecutive_failures=1, open_seconds=20)
    with gateway(snapshot, rules, NO_LIMIT) as client:
        first = client.post(CHAT, json=chat("all-down"))
        assert first.status_code == 429, "the last attempt's error"
        assert provider.stats.models == {"fake/fail=500": 1, "fake/fail=429": 1}
        second = client.post(CHAT, json=chat("all-down"))
        assert second.status_code == 503
        assert error(second)["code"] == "upstream_overloaded"
        assert 19 <= int(second.headers["retry-after"]) <= 20
        assert provider.stats.models == {"fake/fail=500": 1, "fake/fail=429": 1}


def test_the_retry_budget_caps_fallbacks(snapshot: Snapshot, upstream: tuple[Slot, str]) -> None:
    provider = FakeProvider()
    upstream[0].app = provider
    # One retry in 10 seconds, and breakers that stay closed, so only the budget decides.
    with gateway(snapshot, NEVER_OPENS, BudgetRules(percent=0, min_per_second=0.1)) as client:
        assert client.post(CHAT, json=chat("after-500")).status_code == 200
        refused = client.post(CHAT, json=chat("after-500"))
        assert refused.status_code == 502
        assert error(refused)["code"] == "upstream_error"
        assert provider.stats.models == {"fake/fail=500": 2, FINE: 1}


def test_a_budget_is_a_share_of_the_routes_traffic(
    snapshot: Snapshot, upstream: tuple[Slot, str]
) -> None:
    provider = FakeProvider()
    upstream[0].app = provider
    with gateway(snapshot, NEVER_OPENS, BudgetRules(percent=50, min_per_second=0)) as client:
        answers = [client.post(CHAT, json=chat("after-500")).status_code for _ in range(6)]
    # Retries may be half of the requests, which are counted before their retry: the second,
    # fourth and sixth requests may fall back.
    assert answers == [502, 200, 502, 200, 502, 200]


@pytest.mark.parametrize(
    ("model", "stream"),
    [("waits", False), ("thinks", True), ("trickles", True)],
    ids=["once", "before-the-stream-starts", "after-it-starts"],
)
def test_a_caller_that_asks_for_a_short_timeout_opens_no_breaker(
    snapshot: Snapshot, upstream: tuple[Slot, str], model: str, stream: bool
) -> None:
    upstream[0].app = FakeProvider()
    quick = {TIMEOUT_MS: "200"}
    with gateway(snapshot, BreakerRules(consecutive_failures=1), NO_LIMIT) as client:
        # The deployment is slow, not failing: one caller in a hurry must not take it away from
        # everyone else.
        for _ in range(3):
            response = client.post(CHAT, json=chat(model, stream=stream), headers=quick)
            if model == "trickles":
                assert response.status_code == 200, "it started, and ends with an error event"
                assert "upstream_timeout" in response.text
            else:
                assert error(response)["code"] == "upstream_timeout"
        # A deployment that misses the route's own first-byte timeout is failing, though.
        assert error(client.post(CHAT, json=chat("slow-headers")))["code"] == "upstream_timeout"
        assert error(client.post(CHAT, json=chat("slow-headers")))["code"] == "upstream_overloaded"
