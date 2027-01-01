"""Rate limits and budgets at the gateway (ADR 0010 and ADR 0012).

The store is the one that counts in memory, standing in for Redis and noting what it is asked.
Prices are $1 and $10 for a million tokens, so an input token costs 1 micro-dollar and an output
token 10.
"""

from __future__ import annotations

import json
import time
from contextlib import ExitStack
from typing import TYPE_CHECKING, Protocol, override

import httpx2
import pytest

from tallygate.core.clock import SystemClock
from tallygate.core.money import Money
from tallygate.dataplane.app import TIMEOUT_MS
from tallygate.dataplane.runtime import build_runtime
from tallygate.limits.limiter import Limiter
from tallygate.limits.memory_store import MemoryStore
from tallygate.testing.server import eventually, running
from tallygate.testing.snapshots import snapshot_of

from .conftest import KEY, SECRETS, dataplane

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pydantic import JsonValue

    from tallygate.limits.asks import Admitted, Ask, Hold, Refused, Settlement
    from tallygate.testing.fake_provider.app import FakeProvider
    from tallygate.testing.server import Slot

    type Json = dict[str, JsonValue]

CHAT = "/v1/chat/completions"
EMBEDDINGS = "/v1/embeddings"
ORG: JsonValue = {"org": True}
PRICES: Json = {"inputUsdPerMillion": 1, "outputUsdPerMillion": 10}
MAX_OUTPUT = 100

DEPLOYMENTS: dict[str, tuple[str, Json]] = {
    "fine": ("tokens=5", {}),
    "long": ("tokens=5000,gap=5ms", {}),
    "down": ("fail=500", {}),
    "silent": ("latency=30s", {}),
    "breaks": ("tokens=5,error_after=2", {}),
    "claude": ("tokens=5", {"provider": "anthropic"}),
    "picky": ("tokens=5,latency=0s", {"paramSupport": {"max_tokens": "drop"}}),
    "embeds": ("", {"capabilities": ["embeddings"]}),
    "unpriced": (
        "tokens=5,ttft=0s",
        {"pricing": {**PRICES, "longContext": {"aboveInputTokens": 10}}},
    ),
}
"""Each has a route of the same name. The value is a script, and changes to the deployment."""
ROUTES: dict[str, list[str]] = {
    "after-down": ["down", "fine"],
    "after-silent": ["silent", "fine"],
    "after-unpriced": ["unpriced", "fine"],
}


def document(kind: str, name: str, spec: Json) -> Json:
    metadata: JsonValue = {"name": name}
    return {
        "apiVersion": "tallygate.dev/v1alpha1",
        "kind": kind,
        "metadata": metadata,
        "spec": spec,
    }


def budget(usd: str = "1", **settings: JsonValue) -> Json:
    spec: Json = {"scope": ORG, "period": "month", "limitUsd": usd, **settings}
    return document("Budget", "monthly", spec)


def rate_limit(**limits: JsonValue) -> Json:
    return document("RateLimit", "burst", {"scope": ORG, **limits})


def configuration(url: str, limits: tuple[Json, ...]) -> str:
    documents = [
        document("Provider", "fake", {"type": "fake", "baseUrl": f"{url}/v1"}),
        document("Provider", "anthropic", {"type": "anthropic", "baseUrl": f"{url}/v1"}),
        *limits,
    ]
    for name, (script, changes) in DEPLOYMENTS.items():
        spec: Json = {
            "provider": "fake",
            "upstreamModel": f"fake/{script}",
            "capabilities": ["chat"],
            "maxOutputTokens": MAX_OUTPUT,
            "pricing": PRICES,
        }
        documents.append(document("Deployment", name, spec | changes))
    for name, targets in {**{name: [name] for name in DEPLOYMENTS}, **ROUTES}.items():
        ordered: JsonValue = [
            {"deployment": target, "priority": number} for number, target in enumerate(targets, 1)
        ]
        timeouts: JsonValue = {"firstByteMs": 300, "idleMs": 300, "totalMs": 5000}
        spec = {"targets": ordered, "timeouts": timeouts}
        documents.append(document("Route", name, spec))
    return "\n---\n".join(json.dumps(one) for one in documents)


class Recorder(MemoryStore):
    """Stands in for Redis."""

    def __init__(self) -> None:
        super().__init__(lambda: time.time_ns() // 1_000_000)
        self.asked: list[Ask] = []
        self.top_ups: list[bool] = []
        self.settled: list[Settlement] = []

    @override
    async def admit(self, ask: Ask) -> Admitted | Refused:
        self.asked.append(ask)
        return await super().admit(ask)

    @override
    async def top_up(self, request_id: str, holds: tuple[Hold, ...]) -> bool:
        self.top_ups.append(await super().top_up(request_id, holds))
        return self.top_ups[-1]

    @override
    async def settle(self, settlement: Settlement) -> None:
        await super().settle(settlement)
        self.settled.append(settlement)

    def only_settlement(self) -> Settlement:
        eventually(lambda: self.settled)
        [settlement] = self.settled
        return settlement


class Gateway(Protocol):
    def __call__(self, *limits: Json, redis: bool = True) -> tuple[httpx2.Client, Recorder]: ...


@pytest.fixture
def limited(upstream: tuple[Slot, str], provider: FakeProvider) -> Iterator[Gateway]:
    """Starts a gateway with these limits."""
    assert provider.stats.requests == 0
    with ExitStack() as opened:

        def start(*limits: Json, redis: bool = True) -> tuple[httpx2.Client, Recorder]:
            snapshot = snapshot_of(configuration(upstream[1], limits), SECRETS, (KEY,))
            runtime = build_runtime(snapshot, SECRETS.keyring, SystemClock())
            store = Recorder()
            limiter = Limiter(store if redis else None, SystemClock())
            url = opened.enter_context(running(dataplane(runtime, limiter=limiter)))
            return opened.enter_context(httpx2.Client(base_url=url, trust_env=False)), store

        yield start


def ask(model: str, **fields: JsonValue) -> Json:
    return {"model": model, "messages": [{"role": "user", "content": "hi"}], **fields}


def error(response: httpx2.Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


def bound(body: Json, output: int = MAX_OUTPUT) -> int:
    """What a request reserves: a token for every two bytes, and the whole answer."""
    return (len(httpx2.Request("POST", "http://x", json=body).content) + 1) // 2 + 10 * output


REAL_COST = 1 + 5 * 10
"""One word in, five out."""


# Rate limits


def test_over_a_rate_limit(limited: Gateway, provider: FakeProvider) -> None:
    client, _ = limited(rate_limit(requestsPerMinute=2))
    answers = [client.post(CHAT, json=ask("fine")) for _ in range(3)]
    assert [answer.status_code for answer in answers] == [200, 200, 429]
    assert [answer.headers["x-ratelimit-remaining-requests"] for answer in answers] == list("100")
    assert {answer.headers["x-ratelimit-limit-requests"] for answer in answers} == {"2"}
    assert error(answers[2]) == (429, "rate_limit_exceeded")
    assert 1 <= int(answers[2].headers["retry-after"]) <= 30
    assert provider.stats.requests == 2


@pytest.mark.parametrize("model", ["fine", "embeds"])
def test_every_kind_of_answer_says_what_is_left(limited: Gateway, model: str) -> None:
    client, _ = limited(rate_limit(requestsPerMinute=10, inputTokensPerMinute=1000))
    if model == "embeds":
        answers = [client.post(EMBEDDINGS, json={"model": model, "input": "hi"})]
    else:
        answers = [client.post(CHAT, json=ask(model, stream=stream)) for stream in (True, False)]
    for answer in answers:
        assert answer.status_code == 200, answer.text
        assert answer.headers["x-ratelimit-limit-input-tokens"] == "1000"
        assert int(answer.headers["x-ratelimit-remaining-input-tokens"]) < 1000


def test_too_many_at_the_same_time(limited: Gateway) -> None:
    client, store = limited(rate_limit(maxConcurrent=1))
    with client.stream("POST", CHAT, json=ask("long", stream=True)) as first:
        assert first.status_code == 200
        refused = client.post(CHAT, json=ask("fine"))
        assert error(refused) == (429, "rate_limit_exceeded")
        assert refused.headers["retry-after"] == "1"
    eventually(lambda: store.settled)
    assert client.post(CHAT, json=ask("fine")).status_code == 200


def test_tokens_are_corrected_to_what_was_used(limited: Gateway) -> None:
    client, store = limited(rate_limit(inputTokensPerMinute=1000, outputTokensPerMinute=1000))
    client.post(CHAT, json=ask("fine"))
    corrected = store.only_settlement().corrections
    assert [one.used for one in corrected] == [1, 5]
    assert corrected[1].bucket.cost == MAX_OUTPUT


def test_a_request_under_no_limit_does_not_touch_the_store(
    limited: Gateway, provider: FakeProvider
) -> None:
    client, store = limited(
        document("RateLimit", "other", {"scope": {"team": "other"}, "requestsPerMinute": 1})
    )
    for _ in range(2):
        answer = client.post(CHAT, json=ask("fine"))
        assert answer.status_code == 200
        assert not any(name.startswith("x-ratelimit") for name in answer.headers)
    assert store.asked == []
    assert provider.last_request is not None
    assert "max_tokens" not in provider.last_request.body


# Budgets


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("model", ["fine", "claude"])
def test_an_answer_is_settled_at_its_cost(limited: Gateway, model: str, stream: bool) -> None:
    client, store = limited(budget())
    body = ask(model, stream=stream)
    assert client.post(CHAT, json=body).status_code == 200
    assert store.only_settlement().spent == Money(REAL_COST)
    [asked] = store.asked
    assert [hold.amount for hold in asked.holds] == [Money(bound(body))]
    assert asked.lease_ms == 65_000


def test_embeddings_are_settled_at_their_cost(limited: Gateway) -> None:
    client, store = limited(budget())
    answer = client.post(EMBEDDINGS, json={"model": "embeds", "input": "hi"})
    assert answer.status_code == 200, answer.text
    assert store.only_settlement().spent == Money(answer.json()["usage"]["prompt_tokens"])


def test_over_a_budget(limited: Gateway, provider: FakeProvider) -> None:
    body = ask("fine")
    client, store = limited(budget(usd=f"0.{bound(body) + REAL_COST - 1:06}"))
    assert client.post(CHAT, json=body).status_code == 200
    eventually(lambda: store.settled)
    refused = client.post(CHAT, json=body)
    assert error(refused) == (402, "budget_exceeded")
    assert "'monthly'" in refused.json()["error"]["message"]
    assert provider.stats.requests == 1
    # A lower limit for the answer costs less, so that one still fits.
    assert client.post(CHAT, json=ask("fine", max_tokens=5)).status_code == 200


@pytest.mark.parametrize(
    ("limits", "fields", "sent"),
    [
        (budget(), {}, MAX_OUTPUT),
        (rate_limit(outputTokensPerMinute=1000), {}, MAX_OUTPUT),
        (rate_limit(requestsPerMinute=1000), {}, None),
        (budget(), {"max_tokens": 7}, 7),
        (budget(), {"max_tokens": None}, MAX_OUTPUT),
    ],
)
def test_the_output_limit_that_is_sent(
    limited: Gateway, provider: FakeProvider, limits: Json, fields: Json, sent: int | None
) -> None:
    client, _ = limited(limits)
    assert client.post(CHAT, json=ask("fine", **fields)).status_code == 200
    assert provider.last_request is not None
    assert provider.last_request.body.get("max_tokens") == sent


def test_another_name_for_the_limit(limited: Gateway, provider: FakeProvider) -> None:
    """The deployment drops the limit that the caller sent, so its own one is reserved."""
    client, store = limited(budget())
    body = ask("picky", max_tokens=7)
    assert client.post(CHAT, json=body).status_code == 200
    assert provider.last_request is not None
    assert "max_tokens" not in provider.last_request.body
    assert provider.last_request.body["max_completion_tokens"] == MAX_OUTPUT
    assert store.asked[0].holds[0].amount == Money(bound(body))


def test_an_error_status_costs_nothing(limited: Gateway) -> None:
    client, store = limited(budget())
    assert client.post(CHAT, json=ask("after-down")).status_code == 200
    assert store.only_settlement().spent == Money(REAL_COST)
    assert store.top_ups == []


def test_a_timeout_may_cost_everything(limited: Gateway) -> None:
    client, store = limited(budget())
    body = ask("after-silent")
    assert client.post(CHAT, json=body).status_code == 200
    assert store.only_settlement().spent == Money(bound(body) + REAL_COST)
    assert store.top_ups == [True]


def test_no_retry_that_the_budget_has_no_room_for(limited: Gateway, provider: FakeProvider) -> None:
    body = ask("after-silent")
    client, store = limited(budget(usd=f"0.{2 * bound(body) - 1:06}"))
    assert error(client.post(CHAT, json=body)) == (504, "upstream_timeout")
    assert store.top_ups == [False]
    assert store.only_settlement().spent == Money(bound(body))
    assert provider.stats.requests == 1


def test_a_stream_that_breaks_costs_the_most_it_could(limited: Gateway) -> None:
    client, store = limited(budget())
    body = ask("breaks", stream=True)
    answer = client.post(CHAT, json=body)
    assert '"error"' in answer.text
    assert store.only_settlement().spent == Money(bound(body))


@pytest.mark.parametrize("stream", [False, True])
def test_a_caller_that_leaves_pays_the_most_it_could(
    limited: Gateway, provider: FakeProvider, stream: bool
) -> None:
    client, store = limited(budget())
    body = ask("long" if stream else "silent", stream=stream)
    if stream:
        with client.stream("POST", CHAT, json=body) as answer:
            next(answer.iter_bytes())
    else:
        with pytest.raises(httpx2.ReadTimeout):
            client.post(CHAT, json=body, timeout=0.1)
    eventually(lambda: provider.stats.cancelled == 1)
    assert store.only_settlement().spent == Money(bound(body))


def test_the_lease_follows_the_timeout_of_the_request(limited: Gateway) -> None:
    client, store = limited(budget())
    client.post(CHAT, json=ask("fine"), headers={TIMEOUT_MS: "2000"})
    assert store.asked[0].lease_ms == 62_000


def test_what_cannot_be_priced(limited: Gateway, provider: FakeProvider) -> None:
    client, _ = limited(budget())
    refused = client.post(CHAT, json=ask("unpriced"))
    assert refused.status_code == 400
    assert "no prices above 10 input tokens" in refused.json()["error"]["message"]
    assert provider.stats.requests == 0
    # A target that can be priced is used instead.
    assert client.post(CHAT, json=ask("after-unpriced")).status_code == 200
    assert provider.stats.models == {"fake/tokens=5": 1}


def test_a_budget_that_only_alerts_refuses_nothing(limited: Gateway) -> None:
    client, store = limited(budget(usd="0", action="alert"))
    assert client.post(CHAT, json=ask("unpriced")).status_code == 200
    # What it used is below the threshold, so that has a price.
    assert store.only_settlement().spent == Money(REAL_COST)


# Without Redis


@pytest.mark.parametrize(
    "limits",
    [
        budget(onStoreFailure="fail_closed"),
        rate_limit(onStoreFailure="fail_closed", requestsPerMinute=10),
    ],
)
def test_limits_that_fail_closed_refuse(
    limited: Gateway, provider: FakeProvider, limits: Json
) -> None:
    client, _ = limited(limits, redis=False)
    refused = client.post(CHAT, json=ask("fine"))
    assert error(refused) == (503, "limits_unavailable")
    assert refused.headers["retry-after"] == "1"
    assert provider.stats.requests == 0


def test_limits_that_fail_open_are_counted_here(limited: Gateway) -> None:
    client, _ = limited(rate_limit(requestsPerMinute=1), redis=False)
    assert client.post(CHAT, json=ask("fine")).status_code == 200
    assert error(client.post(CHAT, json=ask("fine"))) == (429, "rate_limit_exceeded")
