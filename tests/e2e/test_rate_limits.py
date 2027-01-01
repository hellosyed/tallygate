"""A burst over a rate limit, sent with the OpenAI SDK to two gateways that share Redis."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import ExitStack
from typing import TYPE_CHECKING

import openai
import pytest

from tallygate.config import tokens
from tallygate.testing.processes import fake_provider, gateway
from tallygate.testing.snapshots import Secrets, snapshot_of, write_snapshot

if TYPE_CHECKING:
    from collections.abc import Iterator

    from openai.types.chat import ChatCompletion

pytestmark = [pytest.mark.e2e, pytest.mark.anyio]

SECRETS = Secrets()
KEY = tokens.issue("gateway key")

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
  upstreamModel: fake/tokens=2
  capabilities: [chat]
  maxOutputTokens: 100
  pricing: {{inputUsdPerMillion: 0, outputUsdPerMillion: 0}}
---
apiVersion: tallygate.dev/v1alpha1
kind: Route
metadata: {{name: chat}}
spec: {{targets: [{{deployment: chat}}]}}
---
apiVersion: tallygate.dev/v1alpha1
kind: RateLimit
metadata: {{name: sixty-a-minute}}
spec: {{scope: {{key: {prefix}}}, requestsPerMinute: 60}}
"""


@pytest.fixture(scope="module")
def gateways(redis_url: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[list[str]]:
    with ExitStack() as stack:
        provider = stack.enter_context(fake_provider())
        kept = tmp_path_factory.mktemp("state") / "snapshot"
        documents = DOCUMENTS.format(url=provider, prefix=json.dumps(KEY.prefix))
        write_snapshot(kept, snapshot_of(documents, SECRETS, (KEY,)), SECRETS)
        yield [
            stack.enter_context(gateway(kept, SECRETS, REDIS_URL=redis_url)).url for _ in range(2)
        ]


async def test_a_burst_of_twice_the_limit(gateways: list[str]) -> None:
    async with (
        openai.AsyncOpenAI(base_url=f"{gateways[0]}/v1", api_key=KEY.text, max_retries=0) as one,
        openai.AsyncOpenAI(base_url=f"{gateways[1]}/v1", api_key=KEY.text, max_retries=0) as two,
    ):

        async def ask(client: openai.AsyncOpenAI) -> ChatCompletion | openai.RateLimitError:
            try:
                return await client.chat.completions.create(
                    model="chat", messages=[{"role": "user", "content": "hi"}]
                )
            except openai.RateLimitError as error:
                return error

        started = time.monotonic()
        answers = await asyncio.gather(*(ask(client) for client in [one, two] * 60))
        # One comes back each second, and the burst takes a moment.
        came_back = int(time.monotonic() - started)
    refused = [answer for answer in answers if isinstance(answer, openai.RateLimitError)]
    assert 60 <= len(answers) - len(refused) <= 60 + came_back
    for error in refused:
        assert error.code == "rate_limit_exceeded"
        assert int(error.response.headers["retry-after"]) >= 1
        assert error.response.headers["x-ratelimit-remaining-requests"] == "0"
