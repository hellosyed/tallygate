"""Faults injected with the fake provider, against real gateway and provider processes.

Each scenario has a route and deployments of its own, so that breakers and retry budgets,
which the gateway keeps per deployment and per route, do not carry from one to the next. The
gateway reads its breaker and budget numbers from its settings, as it would in production.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import TYPE_CHECKING

import httpx2
import pytest

from tallygate.config import tokens
from tallygate.testing.processes import free_port, tallygate
from tallygate.testing.snapshots import Secrets, snapshot_of, write_snapshot

if TYPE_CHECKING:
    from collections.abc import Iterator
    from contextlib import AbstractContextManager

    from pydantic import JsonValue

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).parents[2]
EXAMPLE = ROOT / "examples" / "config" / "local.yaml"

SECRETS = Secrets()
KEY = tokens.issue("gateway key")

OPEN_SECONDS = 2
SETTINGS = {
    "TALLYGATE_DATAPLANE_BREAKER_FAILURES": "3",
    "TALLYGATE_DATAPLANE_BREAKER_OPEN_SECONDS": str(OPEN_SECONDS),
    # One retry for each route in 10 seconds.
    "TALLYGATE_DATAPLANE_RETRY_BUDGET_PERCENT": "0",
    "TALLYGATE_DATAPLANE_RETRY_BUDGET_PER_SECOND": "0.1",
}

QUICK: dict[str, JsonValue] = {"connectMs": 300, "firstByteMs": 300, "idleMs": 300}
FAILURES = {
    "429": "fail=429",
    "500": "fail=500",
    "503": "fail=503",
    "timeout": "latency=30s",
}
"""The first target's script for each kind of failure that falls back."""


def deployment(name: str, model: str, provider: str = "fake") -> str:
    return f"""\
---
apiVersion: tallygate.dev/v1alpha1
kind: Deployment
metadata: {{name: {name}}}
spec:
  provider: {provider}
  upstreamModel: "{model}"
  capabilities: [chat]
  maxOutputTokens: 1000
  pricing: {{inputUsdPerMillion: 0, outputUsdPerMillion: 0}}
"""


def route(name: str, targets: list[str], **spec: JsonValue) -> str:
    listed = [{"deployment": target, "priority": n} for n, target in enumerate(targets, 1)]
    body = {"strategy": "priority", "targets": listed, **spec}
    return f"""\
---
apiVersion: tallygate.dev/v1alpha1
kind: Route
metadata: {{name: {name}}}
spec: {json.dumps(body)}
"""


def fallback(kind: str, stream: bool) -> tuple[str, str, str]:
    """The route for one fallback scenario, and the models of its two targets."""
    tag = f"{kind}-{'stream' if stream else 'once'}"
    # A token count of its own tells this scenario's requests apart in the provider's counts.
    tokens = 20 + list(FAILURES).index(kind) * 2 + stream
    return f"after-{tag}", f"fake/{FAILURES[kind]},tokens={tokens}", f"fake/tokens={tokens}"


def documents(fake: str, comeback: str) -> str:
    parts = [EXAMPLE.read_text().replace("http://127.0.0.1:9090", fake)]
    parts.append(
        f"""\
---
apiVersion: tallygate.dev/v1alpha1
kind: Provider
metadata: {{name: comeback}}
spec: {{type: openai_compatible, baseUrl: "{comeback}/v1"}}
"""
    )
    for kind in FAILURES:
        for stream in (False, True):
            name, failing, fine = fallback(kind, stream)
            parts += [deployment(f"{name}-1", failing), deployment(f"{name}-2", fine)]
            timeouts = QUICK if kind == "timeout" else {}
            parts.append(route(name, [f"{name}-1", f"{name}-2"], timeouts=timeouts))
    parts += [
        deployment("drops-1", "fake/tokens=40,drop_after=2"),
        deployment("drops-2", "fake/tokens=41"),
        route("drops-late", ["drops-1", "drops-2"], timeouts=QUICK),
        deployment("budgeted-1", "fake/fail=429,tokens=42"),
        deployment("budgeted-2", "fake/tokens=42"),
        route("budgeted", ["budgeted-1", "budgeted-2"]),
        deployment("comeback", "fake/tokens=43", provider="comeback"),
        route("comeback", ["comeback"], retry={"maxAttempts": 1}),
    ]
    return "".join(parts)


class Comeback:
    """A second provider, which is down until it is started, on the same port each time."""

    def __init__(self) -> None:
        self.url = f"http://127.0.0.1:{free_port()}"

    def running(self) -> AbstractContextManager[object]:
        port = self.url.rsplit(":", 1)[1]
        return tallygate("fake-provider", "--port", port, ready=f"{self.url}/v1/models")


@pytest.fixture(scope="module")
def provider() -> Iterator[str]:
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    with tallygate("fake-provider", "--port", str(port), ready=f"{url}/v1/models"):
        yield url


@pytest.fixture(scope="module")
def comeback() -> Comeback:
    return Comeback()


@pytest.fixture(scope="module")
def gateway(
    provider: str, comeback: Comeback, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[str]:
    kept = tmp_path_factory.mktemp("state") / "snapshot"
    write_snapshot(kept, snapshot_of(documents(provider, comeback.url), SECRETS, (KEY,)), SECRETS)
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    with tallygate(
        "dataplane",
        ready=f"{url}/readyz",
        TALLYGATE_DATAPLANE_CONTROL_PLANE_URL=f"http://127.0.0.1:{free_port()}",
        TALLYGATE_DATAPLANE_SNAPSHOT_FILE=str(kept),
        TALLYGATE_DATAPLANE_POLL_SECONDS="300",
        TALLYGATE_DATAPLANE_PORT=str(port),
        TALLYGATE_DATAPLANE_ALLOW_PRIVATE_UPSTREAMS="true",
        **SETTINGS,
        **SECRETS.environment,
    ):
        yield url


@pytest.fixture
def client(gateway: str) -> Iterator[httpx2.Client]:
    headers = {"authorization": f"Bearer {KEY.text}"}
    with httpx2.Client(base_url=gateway, headers=headers, trust_env=False, timeout=30) as client:
        yield client


def ask(client: httpx2.Client, model: str, *, stream: bool = False) -> httpx2.Response:
    body = {"model": model, "messages": [{"role": "user", "content": "Say hello."}]}
    return client.post("/v1/chat/completions", json=body | {"stream": stream})


def models(provider: str) -> dict[str, int]:
    counts: dict[str, int] = httpx2.get(f"{provider}/fake/stats", trust_env=False).json()["models"]
    return counts


def events(response: httpx2.Response) -> list[str]:
    lines = response.text.splitlines()
    return [line.removeprefix("data: ") for line in lines if line.startswith("data: ")]


@pytest.mark.parametrize("stream", [False, True], ids=["once", "stream"])
@pytest.mark.parametrize("kind", list(FAILURES))
def test_a_failed_first_target_falls_back(
    client: httpx2.Client, provider: str, kind: str, stream: bool
) -> None:
    name, failing, fine = fallback(kind, stream)
    response = ask(client, name, stream=stream)
    assert response.status_code == 200, response.text
    if stream:
        assert events(response)[-1] == "[DONE]"
    counts = models(provider)
    assert (counts.get(failing), counts.get(fine)) == (1, 1)


def test_a_stream_is_not_tried_again_after_its_first_content(
    client: httpx2.Client, provider: str
) -> None:
    response = ask(client, "drops-late", stream=True)
    assert response.status_code == 200, "the caller already has part of the answer"
    last = json.loads(events(response)[-1])
    assert last["error"]["code"] == "upstream_error"
    counts = models(provider)
    assert counts.get("fake/tokens=40,drop_after=2") == 1
    assert "fake/tokens=41" not in counts


def test_the_retry_budget_caps_fallbacks(client: httpx2.Client, provider: str) -> None:
    assert ask(client, "budgeted").status_code == 200
    refused = ask(client, "budgeted")
    assert refused.status_code == 429, "the first target's error, without another attempt"
    counts = models(provider)
    assert (counts.get("fake/fail=429,tokens=42"), counts.get("fake/tokens=42")) == (2, 1)


def test_a_breaker_opens_and_closes_again_once_the_provider_is_back(
    client: httpx2.Client, comeback: Comeback
) -> None:
    for _ in range(3):
        assert ask(client, "comeback").json()["error"]["code"] == "upstream_error"
    skipped = ask(client, "comeback")
    assert skipped.status_code == 503
    assert skipped.json()["error"]["code"] == "upstream_overloaded"
    assert 1 <= int(skipped.headers["retry-after"]) <= OPEN_SECONDS
    with comeback.running():
        # Open until a probe goes through, after the open time.
        deadline = time.monotonic() + 10 * OPEN_SECONDS
        while (answer := ask(client, "comeback")).status_code != 200:
            assert answer.status_code == 503, answer.text
            assert time.monotonic() < deadline, "the breaker never closed"
            time.sleep(0.1)
        assert ask(client, "comeback").status_code == 200
