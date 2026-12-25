"""A route that falls back from a rate-limited provider to another, seen through the OpenAI SDK.

Traces of the two attempts are not checked here yet: the gateway does not export traces.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import httpx2
import openai
import pytest

from tallygate.config import tokens
from tallygate.testing.processes import free_port, tallygate
from tallygate.testing.snapshots import Secrets, snapshot_of, write_snapshot

if TYPE_CHECKING:
    from collections.abc import Iterator

    from openai.types.chat import ChatCompletionMessageParam

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).parents[2]
EXAMPLE = ROOT / "examples" / "config" / "local.yaml"

SECRETS = Secrets()
KEY = tokens.issue("gateway key")

HELLO: list[ChatCompletionMessageParam] = [{"role": "user", "content": "Say hello."}]

LIMITED = "fake/fail=429,retry_after=30s"
CLAUDE = "fake/tokens=7"

ROUTE = """\
---
apiVersion: tallygate.dev/v1alpha1
kind: Provider
metadata: {{name: anthropic}}
spec: {{type: anthropic, baseUrl: "{url}/v1"}}
---
apiVersion: tallygate.dev/v1alpha1
kind: Deployment
metadata: {{name: openai-limited}}
spec:
  provider: fake
  upstreamModel: "{limited}"
  capabilities: [chat]
  maxOutputTokens: 1000
  pricing: {{inputUsdPerMillion: 0, outputUsdPerMillion: 0}}
---
apiVersion: tallygate.dev/v1alpha1
kind: Deployment
metadata: {{name: anthropic-fine}}
spec:
  provider: anthropic
  upstreamModel: "{claude}"
  capabilities: [chat]
  maxOutputTokens: 1000
  pricing: {{inputUsdPerMillion: 0, outputUsdPerMillion: 0}}
---
apiVersion: tallygate.dev/v1alpha1
kind: Route
metadata: {{name: with-fallback}}
spec:
  strategy: priority
  targets:
    - {{deployment: openai-limited, priority: 1}}
    - {{deployment: anthropic-fine, priority: 2}}
"""


@pytest.fixture(scope="module")
def provider() -> Iterator[str]:
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    with tallygate("fake-provider", "--port", str(port), ready=f"{url}/v1/models"):
        yield url


@pytest.fixture(scope="module")
def gateway(provider: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    example = EXAMPLE.read_text().replace("http://127.0.0.1:9090", provider)
    documents = example + ROUTE.format(url=provider, limited=LIMITED, claude=CLAUDE)
    kept = tmp_path_factory.mktemp("state") / "snapshot"
    write_snapshot(kept, snapshot_of(documents, SECRETS, (KEY,)), SECRETS)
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
        **SECRETS.environment,
    ):
        yield url


@pytest.fixture
def client(gateway: str) -> Iterator[openai.OpenAI]:
    # No retries of its own, so that only the gateway's fallback can make this work.
    with openai.OpenAI(base_url=f"{gateway}/v1", api_key=KEY.text, max_retries=0) as client:
        yield client


def models(provider: str) -> dict[str, int]:
    counts: dict[str, int] = httpx2.get(f"{provider}/fake/stats", trust_env=False).json()["models"]
    return counts


def test_a_rate_limited_first_target_falls_back(client: openai.OpenAI, provider: str) -> None:
    before = models(provider)
    answer = client.chat.completions.create(model="with-fallback", messages=HELLO)
    assert answer.choices[0].message.content == "the quick brown fox jumps over the"
    assert answer.choices[0].finish_reason == "stop"
    after = models(provider)
    assert after.get(LIMITED, 0) - before.get(LIMITED, 0) == 1
    assert after.get(CLAUDE, 0) - before.get(CLAUDE, 0) == 1


def test_a_stream_falls_back_too(client: openai.OpenAI, provider: str) -> None:
    before = models(provider)
    stream = client.chat.completions.create(model="with-fallback", messages=HELLO, stream=True)
    text = "".join(choice.delta.content or "" for chunk in stream for choice in chunk.choices)
    assert text == "the quick brown fox jumps over the"
    after = models(provider)
    assert after.get(LIMITED, 0) - before.get(LIMITED, 0) == 1
    assert after.get(CLAUDE, 0) - before.get(CLAUDE, 0) == 1
