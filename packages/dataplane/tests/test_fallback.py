"""Routes with several targets: a failed attempt moves to the next one (ADR 0023)."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING

import pytest

from tallygate.dataplane.app import DROPPED_PARAMS

from .test_api import CHAT, chat, error
from .test_streaming import events, words

if TYPE_CHECKING:
    import httpx2

    from tallygate.testing.fake_provider.app import FakeProvider

FINE = "fake/tokens=5"


def tried(provider: FakeProvider) -> dict[str, int]:
    return provider.stats.models


@pytest.mark.parametrize(
    ("route", "first"),
    [
        ("after-429", "fake/fail=429"),
        ("after-500", "fake/fail=500"),
        ("after-timeout", "fake/latency=30s"),
    ],
)
@pytest.mark.parametrize("stream", [False, True])
def test_a_failed_first_target_falls_back(
    client: httpx2.Client, provider: FakeProvider, route: str, first: str, stream: bool
) -> None:
    response = client.post(CHAT, json=chat(route, stream=stream))
    assert response.status_code == 200
    answer = words(response.content) if stream else response.json()["choices"][0]["message"]
    assert "the quick brown fox jumps" in str(answer)
    assert tried(provider) == {first: 1, FINE: 1}


@pytest.mark.parametrize("stream", [False, True])
def test_a_stream_that_says_nothing_falls_back(
    client: httpx2.Client, provider: FakeProvider, stream: bool
) -> None:
    response = client.post(CHAT, json=chat("after-silence", stream=stream))
    assert response.status_code == 200
    assert tried(provider) == {"fake/tokens=5,stall_after=0": 1, FINE: 1}


def test_a_stream_is_not_retried_after_its_first_content(
    client: httpx2.Client, provider: FakeProvider
) -> None:
    response = client.post(CHAT, json=chat("not-after-content", stream=True))
    assert response.status_code == 200
    assert words(response.content).startswith("the quick")
    assert json.loads(events(response.content)[-1])["error"]["code"] == "upstream_error"
    assert tried(provider) == {"fake/tokens=5,error_after=2": 1}


def test_a_failure_that_another_attempt_cannot_fix_is_not_retried(
    client: httpx2.Client, provider: FakeProvider
) -> None:
    response = client.post(CHAT, json=chat("not-after-400"))
    assert response.status_code == 400
    assert error(response)["code"] == "upstream_bad_request"
    assert tried(provider) == {"fake/fail=400": 1}


def test_the_total_timeout_covers_every_attempt(
    client: httpx2.Client, provider: FakeProvider
) -> None:
    started = time.monotonic()
    response = client.post(CHAT, json=chat("out-of-time"))
    took = time.monotonic() - started
    assert response.status_code == 504
    assert error(response)["code"] == "upstream_timeout"
    # The first attempt waits 400 ms for a first byte, which leaves 200 ms for the second and
    # nothing for the third. It never takes the 30 seconds the provider would, however slow
    # the machine.
    assert tried(provider) == {"fake/latency=30s": 1, "fake/latency=30s,tokens=4": 1}
    assert 0.6 <= took < 5


def test_the_total_timeout_covers_every_attempt_of_a_stream(
    client: httpx2.Client, provider: FakeProvider
) -> None:
    # Both send their headers and then nothing, so the second runs out of the total while the
    # gateway waits for its first content.
    response = client.post(CHAT, json=chat("stream-out-of-time", stream=True))
    assert response.status_code == 504
    assert error(response)["code"] == "upstream_timeout"
    assert tried(provider) == {"fake/tokens=5,stall_after=0": 1, "fake/tokens=4,stall_after=0": 1}


def test_embeddings_fall_back(client: httpx2.Client, provider: FakeProvider) -> None:
    response = client.post("/v1/embeddings", json={"model": "embeddings-after-503", "input": "a"})
    assert response.status_code == 200
    assert response.json()["data"]
    assert tried(provider) == {"fake/fail=503": 1, "fake/": 1}


@pytest.mark.parametrize(("route", "header"), [("from-picky", None), ("to-picky", "temperature")])
@pytest.mark.parametrize("stream", [False, True])
def test_the_dropped_parameters_are_those_of_the_target_that_answered(
    client: httpx2.Client, provider: FakeProvider, route: str, header: str | None, stream: bool
) -> None:
    response = client.post(CHAT, json=chat(route, temperature=0.5, stream=stream))
    assert response.status_code == 200
    assert response.headers.get(DROPPED_PARAMS) == header
    assert sum(tried(provider).values()) == 2
    received = provider.last_request
    assert received is not None
    assert ("temperature" in received.body) is (header is None)


def test_a_target_that_refuses_a_parameter_is_left_out(
    client: httpx2.Client, provider: FakeProvider
) -> None:
    # The fallback refuses logprobs, so the caller sees the first target's failure, which it can
    # retry, rather than a refusal it cannot fix.
    response = client.post(CHAT, json=chat("to-refusal", logprobs=True))
    assert response.status_code == 429
    assert tried(provider) == {"fake/fail=429": 3}

    response = client.post(CHAT, json=chat("past-refusal", logprobs=True))
    assert response.status_code == 200
    assert tried(provider) == {"fake/fail=429": 3, FINE: 1}


def test_a_route_where_every_target_refuses_gives_the_refusal(client: httpx2.Client) -> None:
    response = client.post(CHAT, json=chat("picky", logprobs=True))
    assert response.status_code == 400
    assert error(response)["param"] == "logprobs"
