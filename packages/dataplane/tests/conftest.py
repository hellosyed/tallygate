"""A gateway in front of the fake provider, both on real sockets."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import httpx2
import pytest

from tallygate.core.clock import SystemClock
from tallygate.dataplane.app import Dataplane
from tallygate.dataplane.static_config import read_config
from tallygate.providers.httpcore_client import HttpcoreClient
from tallygate.testing.fake_provider.app import FakeProvider
from tallygate.testing.server import Slot, running

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pydantic import JsonValue

MAX_REQUEST_BYTES = 2 * 1024 * 1024

PATIENT: dict[str, JsonValue] = {}
IMPATIENT: dict[str, JsonValue] = {"firstByteMs": 150, "idleMs": 150}

ROUTES: dict[str, tuple[str, dict[str, JsonValue]]] = {
    "chat": ("tokens=5", PATIENT),
    "slow-headers": ("latency=30s", IMPATIENT),
    "waits": ("latency=30s", PATIENT),
    **{
        f"status-{status}": (f"fail={status},retry_after=7s", PATIENT)
        for status in (400, 401, 404, 429, 500, 503)
    },
}
"""Model aliases, the script that the fake provider follows for each, and its timeouts."""


def configuration(url: str) -> str:
    def document(kind: str, name: str, spec: JsonValue) -> str:
        metadata: JsonValue = {"name": name}
        return json.dumps(
            {
                "apiVersion": "tallygate.dev/v1alpha1",
                "kind": kind,
                "metadata": metadata,
                "spec": spec,
            }
        )

    def model(name: str, script: str, capability: str, timeouts: dict[str, JsonValue]) -> list[str]:
        deployment: JsonValue = {
            "provider": "fake",
            "upstreamModel": f"fake/{script}",
            "capabilities": [capability],
            "maxOutputTokens": 1000,
            "pricing": {"inputUsdPerMillion": 0, "outputUsdPerMillion": 0},
        }
        route: JsonValue = {"targets": [{"deployment": name}], "timeouts": timeouts}
        return [document("Deployment", name, deployment), document("Route", name, route)]

    credential: JsonValue = {"valueFrom": {"env": "FAKE_KEY"}}
    provider: JsonValue = {"type": "fake", "baseUrl": f"{url}/v1", "credential": "key"}
    documents = [document("Credential", "key", credential), document("Provider", "fake", provider)]
    for name, (script, timeouts) in ROUTES.items():
        documents += model(name, script, "chat", timeouts)
    documents += model("embed", "", "embeddings", PATIENT)
    return "\n---\n".join(documents)


@pytest.fixture(scope="session")
def upstream() -> Iterator[tuple[Slot, str]]:
    """Whatever app is in the slot plays the provider."""
    slot = Slot()
    with running(slot) as url:
        yield slot, url


@pytest.fixture(scope="session")
def gateway(upstream: tuple[Slot, str]) -> Iterator[str]:
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("FAKE_KEY", "fake-secret")
        config = read_config(configuration(upstream[1]), SystemClock())
    dataplane = Dataplane(
        config, lambda: HttpcoreClient(allow_private=True), max_request_bytes=MAX_REQUEST_BYTES
    )
    with running(dataplane.app()) as url:
        yield url


@pytest.fixture
def provider(upstream: tuple[Slot, str]) -> FakeProvider:
    provider = FakeProvider()
    upstream[0].app = provider
    return provider


@pytest.fixture
def client(gateway: str, provider: FakeProvider) -> Iterator[httpx2.Client]:
    assert provider.stats.requests == 0
    with httpx2.Client(base_url=gateway, trust_env=False) as client:
        yield client
