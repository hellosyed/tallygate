"""Budgets under fire, in two gateways that share Redis (ADR 0010)."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx2
import openai
import pytest
from redis import Redis

from tallygate.config import tokens
from tallygate.testing.processes import fake_provider, gateway
from tallygate.testing.server import eventually
from tallygate.testing.snapshots import Secrets, snapshot_of, write_snapshot

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tallygate.testing.processes import RunningGateway

pytestmark = pytest.mark.e2e

SECRETS = Secrets()
MANY = tokens.issue("gateway key")
"""Has a budget of $1."""
LONELY = tokens.issue("gateway key")
"""Has a budget for one request at a time."""

MICROS = 1_000_000
COST = 20_001
"""Of one answer: a word in for 1 micro-dollar, and 20 out for 1,000 each."""
MOST = 50_100
"""More than what one request reserves: 50 tokens out, and fewer than 100 in."""

DOCUMENTS = """\
apiVersion: tallygate.dev/v1alpha1
kind: Provider
metadata: {{name: fake}}
spec: {{type: fake, baseUrl: "{url}/v1"}}
---
apiVersion: tallygate.dev/v1alpha1
kind: Deployment
metadata: {{name: chat}}
spec:
  provider: fake
  upstreamModel: fake/tokens=20
  capabilities: [chat]
  maxOutputTokens: 50
  pricing: {{inputUsdPerMillion: 1, outputUsdPerMillion: 1000}}
---
apiVersion: tallygate.dev/v1alpha1
kind: Deployment
metadata: {{name: slow}}
spec:
  provider: fake
  upstreamModel: fake/latency=30s
  capabilities: [chat]
  maxOutputTokens: 50
  pricing: {{inputUsdPerMillion: 1, outputUsdPerMillion: 1000}}
---
apiVersion: tallygate.dev/v1alpha1
kind: Route
metadata: {{name: chat}}
spec: {{targets: [{{deployment: chat}}]}}
---
apiVersion: tallygate.dev/v1alpha1
kind: Route
metadata: {{name: slow}}
spec:
  targets: [{{deployment: slow}}]
  timeouts: {{connectMs: 1500, firstByteMs: 1500, idleMs: 1500, totalMs: 1500}}
---
apiVersion: tallygate.dev/v1alpha1
kind: Budget
metadata: {{name: one-dollar}}
spec: {{scope: {{key: {many}}}, period: month, limitUsd: 1}}
---
apiVersion: tallygate.dev/v1alpha1
kind: Budget
metadata: {{name: one-request}}
spec: {{scope: {{key: {lonely}}}, period: month, limitUsd: 0.06}}
"""


@dataclass(frozen=True)
class Started:
    provider: str
    gateways: tuple[RunningGateway, RunningGateway]
    budgets: dict[str, str]
    """Their ids, by name."""


@pytest.fixture(scope="module")
def started(redis_url: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Started]:
    with ExitStack() as stack:
        provider = stack.enter_context(fake_provider())
        kept = tmp_path_factory.mktemp("state") / "snapshot"
        documents = DOCUMENTS.format(
            url=provider, many=json.dumps(MANY.prefix), lonely=json.dumps(LONELY.prefix)
        )
        snapshot = snapshot_of(documents, SECRETS, (MANY, LONELY))
        write_snapshot(kept, snapshot, SECRETS)
        one, two = (
            stack.enter_context(
                gateway(kept, SECRETS, REDIS_URL=redis_url, LEASE_GRACE_SECONDS="1")
            )
            for _ in range(2)
        )
        budgets = {budget.name: str(budget.id) for budget in snapshot.config.budgets}
        yield Started(provider, (one, two), budgets)


def totals(redis_url: str, budget: str) -> dict[str, int]:
    """What Redis holds for a budget in this period."""
    with Redis.from_url(redis_url, decode_responses=True) as client:
        keys = [str(key) for key in client.scan_iter(f"tallygate:bud:{budget}:*")]
        # The others hold the amount and the lease of each request.
        [key] = [key for key in keys if key.count(":") == 3]
        return {name: int(client.hget(key, name) or 0) for name in ("spent", "reserved")}


async def spend_it(urls: list[str]) -> int:
    """Ask until nothing is left, and count the answers."""
    clients = [
        openai.AsyncOpenAI(base_url=f"{url}/v1", api_key=MANY.text, max_retries=0) for url in urls
    ]

    async def refusal(client: openai.AsyncOpenAI) -> tuple[int, str | None] | None:
        try:
            await client.chat.completions.create(
                model="chat", messages=[{"role": "user", "content": "hi"}]
            )
        except openai.APIStatusError as error:
            return error.status_code, error.code
        return None

    refusals = await asyncio.gather(*(refusal(client) for client in clients * 100))
    assert set(refusals) <= {None, (402, "budget_exceeded")}
    answered = refusals.count(None)
    assert 0 < answered < 200
    # Then one at a time, until even one more could cost too much.
    while await refusal(clients[answered % 2]) is None:
        answered += 1
        assert answered * COST <= MICROS
    for client in clients:
        await client.close()
    return answered


def test_two_hundred_requests_and_one_dollar(redis_url: str, started: Started) -> None:
    answered = asyncio.run(spend_it([one.url for one in started.gateways]))
    budget = started.budgets["one-dollar"]
    eventually(lambda: totals(redis_url, budget)["reserved"] == 0)
    spent = totals(redis_url, budget)["spent"]
    assert spent == answered * COST
    assert MICROS - MOST < spent <= MICROS


def test_a_gateway_that_dies_gives_back_what_it_reserved(started: Started) -> None:
    doomed, other = started.gateways

    def ask(url: str, model: str) -> int:
        return httpx2.post(
            f"{url}/v1/chat/completions",
            json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
            headers={"authorization": f"Bearer {LONELY.text}"},
            trust_env=False,
        ).status_code

    def is_asking() -> bool:
        stats = httpx2.get(f"{started.provider}/fake/stats", trust_env=False).json()
        return bool(stats["active"])

    with ThreadPoolExecutor() as pool:
        asking = pool.submit(ask, doomed.url, "slow")
        eventually(is_asking)
        doomed.process.kill()
        with pytest.raises(httpx2.TransportError):
            asking.result()
    assert ask(other.url, "chat") == 402
    # The lease is the route's 1.5 seconds and one more.
    eventually(lambda: ask(other.url, "chat") == 200)
