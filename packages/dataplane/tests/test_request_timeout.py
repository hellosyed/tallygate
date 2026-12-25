"""A request can shorten its route's total timeout, never lengthen it (ADR 0023)."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import pytest

from tallygate.dataplane.app import TIMEOUT_MS

from .test_api import CHAT, chat, error

if TYPE_CHECKING:
    import httpx2

    from tallygate.testing.fake_provider.app import FakeProvider

EMBEDDINGS = "/v1/embeddings"


def timed(client: httpx2.Client, path: str, body: object, timeout: str) -> tuple[int, float]:
    started = time.monotonic()
    response = client.post(path, json=body, headers={TIMEOUT_MS: timeout})
    if response.status_code != 200:
        assert error(response)["code"] == "upstream_timeout", response.text
    return response.status_code, time.monotonic() - started


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (CHAT, chat("waits")),
        (CHAT, chat("thinks", stream=True)),
        (EMBEDDINGS, {"model": "embeds-slowly", "input": "hello"}),
    ],
    ids=["chat", "stream", "embeddings"],
)
def test_a_shorter_timeout_ends_the_request_sooner(
    client: httpx2.Client, path: str, body: object
) -> None:
    status, took = timed(client, path, body, "300")
    assert status == 504
    # Far less than the 30 seconds the provider would take, however slow the machine.
    assert 0.3 <= took < 5


@pytest.mark.parametrize("timeout", ["1", "10"])
def test_a_timeout_too_short_for_any_attempt_is_a_timeout(
    client: httpx2.Client, provider: FakeProvider, timeout: str
) -> None:
    status, _ = timed(client, CHAT, chat("chat"), timeout)
    assert status == 504
    assert provider.stats.models == {}, "no provider was asked"


@pytest.mark.parametrize("timeout", ["60000", "2147483647", "9" * 20])
def test_a_longer_timeout_is_the_routes(
    client: httpx2.Client, provider: FakeProvider, timeout: str
) -> None:
    # The route allows 600 ms in all.
    status, took = timed(client, CHAT, chat("out-of-time"), timeout)
    assert status == 504
    assert took < 5
    assert provider.stats.models == {"fake/latency=30s": 1, "fake/latency=30s,tokens=4": 1}


def test_a_timeout_that_is_long_enough_changes_nothing(client: httpx2.Client) -> None:
    status, _ = timed(client, CHAT, chat("chat"), "60000")
    assert status == 200


@pytest.mark.parametrize("value", ["0", "-5", "+5", "1_000", "1.5", "5s", "abc", "1" * 21, ""])
def test_a_timeout_that_is_not_a_number_of_milliseconds_is_refused(
    client: httpx2.Client, provider: FakeProvider, value: str
) -> None:
    response = client.post(CHAT, json=chat("chat"), headers={TIMEOUT_MS: value})
    assert response.status_code == 400
    assert error(response)["type"] == "invalid_request_error"
    assert TIMEOUT_MS in str(error(response)["message"])
    assert provider.stats.models == {}
