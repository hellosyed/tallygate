"""A gateway in front of the fake provider, both on real sockets."""

from __future__ import annotations

import asyncio
import json
import secrets
from typing import TYPE_CHECKING

import httpx2
import pytest

from tallygate.config import tokens
from tallygate.core.clock import SystemClock
from tallygate.dataplane.app import Dataplane
from tallygate.dataplane.auth import Authenticator
from tallygate.dataplane.runtime import Current, build_runtime
from tallygate.providers.httpcore_client import HttpcoreClient
from tallygate.routing.health import BreakerRules, BudgetRules, Health
from tallygate.testing.fake_provider.app import FakeProvider
from tallygate.testing.server import Slot, running
from tallygate.testing.snapshots import Secrets, sending, snapshot_of

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pydantic import JsonValue
    from starlette.types import ASGIApp, Receive, Scope, Send

    from tallygate.config.snapshot import Snapshot
    from tallygate.dataplane.runtime import Runtime
    from tallygate.limits.limiter import Limiter

MAX_REQUEST_BYTES = 2 * 1024 * 1024

PATIENT: dict[str, JsonValue] = {}
NO_WAITING_TO_START: dict[str, JsonValue] = {"firstByteMs": 150}
NO_PAUSES: dict[str, JsonValue] = {"idleMs": 300}

ROUTES: dict[str, tuple[str, dict[str, JsonValue]]] = {
    "chat": ("tokens=5", PATIENT),
    "picky": ("tokens=5", PATIENT),
    "slow-headers": ("latency=30s", NO_WAITING_TO_START),
    "waits": ("latency=30s", PATIENT),
    "thinks": ("ttft=30s", PATIENT),
    "thinks-too-long": ("ttft=30s", NO_PAUSES),
    "trickles": ("tokens=5000,gap=10ms", PATIENT),
    "never-ends": (
        "tokens=5000,gap=10ms",
        {"connectMs": 500, "firstByteMs": 500, "idleMs": 500, "totalMs": 600},
    ),
    **{
        f"{verb}-{after}": (f"tokens=5,{instruction}_after={after}", NO_PAUSES)
        for verb, instruction in (("stalls", "stall"), ("drops", "drop"), ("breaks", "error"))
        for after in (0, 2)
    },
    **{
        f"status-{status}": (f"fail={status},retry_after=7s", PATIENT)
        for status in (400, 401, 404, 429, 500, 503)
    },
}
"""Model aliases, the script that the fake provider follows for each, and its timeouts."""


CLAUDE_ROUTES = {
    "claude": "tokens=5",
    "claude-tools": "tokens=2,tools=2,thinking=9",
    "claude-breaks": "tokens=5,error_after=2",
    "claude-forced": "tokens=5",
}
"""The same for a provider in the Anthropic format."""

PARAM_SUPPORT: dict[str, dict[str, JsonValue]] = {
    "picky": {
        "temperature": "drop",
        "seed": "drop",
        "x_unknown": "drop",
        "logprobs": "reject",
        "forced_tool_choice": "reject",
        "prefill": "reject",
    },
    "claude-forced": {"forced_tool_choice": "allow", "temperature": "allow"},
    "picky-limited": {"temperature": "drop"},
    "picky-fine": {"temperature": "drop"},
    "no-logprobs": {"logprobs": "reject"},
}
"""What the deployments behind some of these aliases do not take."""


FALLBACK_DEPLOYMENTS = {
    "limited": ("fail=429", "chat"),
    "down": ("fail=500", "chat"),
    "refuses": ("fail=400", "chat"),
    "unhurried": ("latency=30s", "chat"),
    "unhurried-too": ("latency=30s,tokens=4", "chat"),
    "silent": ("tokens=5,stall_after=0", "chat"),
    "silent-too": ("tokens=4,stall_after=0", "chat"),
    "breaks-late": ("tokens=5,error_after=2", "chat"),
    "fine": ("tokens=5", "chat"),
    "flaky": ("tokens=2", "chat"),
    "picky-limited": ("fail=429,tokens=2", "chat"),
    "picky-fine": ("tokens=3", "chat"),
    "no-logprobs": ("tokens=6", "chat"),
    "embeds-down": ("fail=503", "embeddings"),
    "embeds": ("", "embeddings"),
    "embeds-slowly": ("latency=30s", "embeddings"),
}
"""Deployments by name, with their script and capability, for routes with several targets."""

QUICK: dict[str, JsonValue] = {"firstByteMs": 300, "idleMs": 300}

FALLBACK_ROUTES: dict[str, tuple[list[str], dict[str, JsonValue]]] = {
    "after-429": (["limited", "fine"], PATIENT),
    "after-500": (["down", "fine"], PATIENT),
    "after-timeout": (["unhurried", "fine"], QUICK),
    "after-silence": (["silent", "fine"], QUICK),
    "not-after-content": (["breaks-late", "fine"], QUICK),
    "not-after-400": (["refuses", "fine"], PATIENT),
    "from-picky": (["picky-limited", "fine"], PATIENT),
    "to-picky": (["limited", "picky-fine"], PATIENT),
    "to-refusal": (["limited", "no-logprobs"], PATIENT),
    "past-refusal": (["no-logprobs", "fine"], PATIENT),
    "out-of-time": (
        ["unhurried", "unhurried-too", "fine"],
        {"connectMs": 400, "firstByteMs": 400, "idleMs": 400, "totalMs": 600},
    ),
    "stream-out-of-time": (
        ["silent", "silent-too", "fine"],
        {"connectMs": 400, "firstByteMs": 400, "idleMs": 400, "totalMs": 600},
    ),
    "flaky-first": (["flaky", "fine"], PATIENT),
    "all-down": (["down", "limited"], PATIENT),
    "embeddings-after-503": (["embeds-down", "embeds"], PATIENT),
    "embeds-slowly": (["embeds-slowly"], PATIENT),
}
"""Routes whose first target fails, the targets in order of priority, and their timeouts."""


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

    def model(
        name: str,
        script: str,
        capability: str,
        timeouts: dict[str, JsonValue],
        provider: str = "fake",
    ) -> list[str]:
        deployment: JsonValue = {
            "provider": provider,
            "upstreamModel": f"fake/{script}",
            "capabilities": [capability],
            "maxOutputTokens": 1000,
            "paramSupport": PARAM_SUPPORT.get(name, {}),
            "pricing": {"inputUsdPerMillion": 0, "outputUsdPerMillion": 0},
        }
        # One attempt: these routes test what a single call does. Retries have their own.
        route: JsonValue = {
            "targets": [{"deployment": name}],
            "timeouts": timeouts,
            "retry": {"maxAttempts": 1},
        }
        return [document("Deployment", name, deployment), document("Route", name, route)]

    credential: JsonValue = {"valueFrom": {"env": "FAKE_KEY"}}
    provider: JsonValue = {"type": "fake", "baseUrl": f"{url}/v1", "credential": "key"}
    anthropic: JsonValue = {"type": "anthropic", "baseUrl": f"{url}/v1", "credential": "key"}
    documents = [
        document("Credential", "key", credential),
        document("Provider", "fake", provider),
        document("Provider", "anthropic", anthropic),
    ]
    for name, (script, timeouts) in ROUTES.items():
        documents += model(name, script, "chat", timeouts)
    for name, script in CLAUDE_ROUTES.items():
        documents += model(name, script, "chat", PATIENT, "anthropic")
    documents += model("embed", "", "embeddings", PATIENT)
    for name, (script, capability) in FALLBACK_DEPLOYMENTS.items():
        documents += model(name, script, capability, PATIENT)[:1]
    for name, (targets, timeouts) in FALLBACK_ROUTES.items():
        spec: JsonValue = {
            "targets": [
                {"deployment": target, "priority": number}
                for number, target in enumerate(targets, 1)
            ],
            "timeouts": timeouts,
        }
        documents.append(document("Route", name, spec))
    return "\n---\n".join(documents)


@pytest.fixture(scope="session")
def upstream() -> Iterator[tuple[Slot, str]]:
    """Whatever app is in the slot plays the provider."""
    slot = Slot()
    with running(slot) as url:
        yield slot, url


SECRETS = Secrets()
KEY = tokens.issue("gateway key")
"""The key that every request to these gateways has, unless it brings its own."""
PROVIDER_SECRET = secrets.token_urlsafe(16)
"""What the gateway sends the fake provider as its credential."""


@pytest.fixture(scope="session")
def snapshot(upstream: tuple[Slot, str]) -> Snapshot:
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("FAKE_KEY", PROVIDER_SECRET)
        return snapshot_of(configuration(upstream[1]), SECRETS, (KEY,))


@pytest.fixture
def runtime(snapshot: Snapshot) -> Runtime:
    """A new one each time: a runtime belongs to one gateway."""
    return build_runtime(snapshot, SECRETS.keyring, SystemClock())


def with_key(app: ASGIApp) -> ASGIApp:
    return sending(KEY, app)


def authenticator() -> Authenticator:
    return Authenticator(SECRETS.peppered, (), SystemClock())


def never_opening() -> Health:
    """Breakers that never open and a budget that never runs out.

    The gateways here are shared by many tests, which must not depend on what earlier ones did
    to a breaker. The tests of breakers and budgets start gateways of their own.
    """
    return Health(
        BreakerRules(consecutive_failures=10**9, min_attempts=10**9),
        BudgetRules(min_per_second=10**9),
        SystemClock().monotonic,
    )


def dataplane(
    runtime: Runtime,
    max_request_bytes: int = MAX_REQUEST_BYTES,
    health: Health | None = None,
    limiter: Limiter | None = None,
) -> ASGIApp:
    current = Current(
        lambda: HttpcoreClient(allow_private=True),
        SystemClock(),
        runtime,
        health=health or never_opening(),
    )
    return with_key(
        Dataplane(
            current, authenticator(), max_request_bytes=max_request_bytes, limiter=limiter
        ).app()
    )


@pytest.fixture(scope="session")
def gateway(snapshot: Snapshot) -> Iterator[str]:
    runtime = build_runtime(snapshot, SECRETS.keyring, SystemClock())
    with running(dataplane(runtime, MAX_REQUEST_BYTES)) as url:
        yield url


@pytest.fixture(scope="module")
def watched_gateway(snapshot: Snapshot) -> Iterator[tuple[Slot, str]]:
    """A gateway whose event loop logs every callback that takes longer than 50 ms.

    Another app can take its place in the slot, to check that this works.
    """
    slot = Slot()
    slot.app = dataplane(build_runtime(snapshot, SECRETS.keyring, SystemClock()), 32 * 1024 * 1024)

    async def watched(scope: Scope, receive: Receive, send: Send) -> None:
        loop = asyncio.get_running_loop()
        loop.slow_callback_duration = 0.05
        loop.set_debug(True)
        await slot(scope, receive, send)

    with running(watched) as url:
        yield slot, url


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
