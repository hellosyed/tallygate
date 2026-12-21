"""The official OpenAI SDK against real processes, started as an operator would start them."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, cast

import httpx2
import openai
import pytest

from tallygate.testing.server import eventually

if TYPE_CHECKING:
    from collections.abc import Iterator

    from openai.types.chat import ChatCompletionFunctionToolParam, ChatCompletionMessageParam

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).parents[2]
EXAMPLE = ROOT / "examples" / "config" / "local.yaml"
TALLYGATE = Path(sys.executable).with_name("tallygate")

HELLO: list[ChatCompletionMessageParam] = [{"role": "user", "content": "Say hello."}]

MORE_ROUTES = {
    "slow": "latency=30s",
    "endless": "tokens=100000,gap=20ms",
    "stalls": "tokens=9,stall_after=3",
    "never-starts": "stall_after=0",
    "breaks": "tokens=9,error_after=3",
    "rate-limited": "fail=429,retry_after=3s",
    "down": "fail=500",
}

ROUTE = """\
---
apiVersion: tallygate.dev/v1alpha1
kind: Deployment
metadata: {{name: {name}}}
spec:
  provider: {provider}
  upstreamModel: "fake/{script}"
  capabilities: [chat]
  maxOutputTokens: 1000
  pricing: {{inputUsdPerMillion: 0, outputUsdPerMillion: 0}}
---
apiVersion: tallygate.dev/v1alpha1
kind: Route
metadata: {{name: {name}}}
spec:
  targets: [{{deployment: {name}}}]
  timeouts: {{idleMs: 500}}
"""


CLAUDE = """\
---
apiVersion: tallygate.dev/v1alpha1
kind: Provider
metadata: {{name: anthropic}}
spec: {{type: anthropic, baseUrl: "{url}/v1"}}
"""


def free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port: int = listener.getsockname()[1]
        return port


@contextmanager
def tallygate(*arguments: str, ready: str, **settings: str) -> Iterator[None]:
    """Run a `tallygate` command until the end of the block."""
    process = subprocess.Popen(  # noqa: S603  # Our own command.
        [TALLYGATE, *arguments],
        env={**os.environ, **settings},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    def is_ready() -> bool:
        assert process.poll() is None, process.communicate()[0]
        try:
            return httpx2.get(ready, trust_env=False).is_success
        except httpx2.TransportError:
            return False

    try:
        eventually(is_ready)
        yield
    finally:
        process.terminate()
        output, _ = process.communicate(timeout=10)
        # Shown by pytest when a test fails.
        sys.stdout.write(output)


@pytest.fixture(scope="module")
def provider() -> Iterator[str]:
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    with tallygate("fake-provider", "--port", str(port), ready=f"{url}/v1/models"):
        yield url


@pytest.fixture(scope="module")
def gateway(provider: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    config = tmp_path_factory.mktemp("config") / "config.yaml"
    routes = [
        ROUTE.format(name=name, script=script, provider="fake")
        for name, script in MORE_ROUTES.items()
    ]
    routes.append(CLAUDE.format(url=provider))
    routes.append(
        ROUTE.format(name="claude", script="tokens=5,tools=1,thinking=9", provider="anthropic")
    )
    example = EXAMPLE.read_text().replace("http://127.0.0.1:9090", provider)
    assert provider in example
    config.write_text(example + "".join(routes))
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    with tallygate(
        "dataplane",
        ready=f"{url}/readyz",
        TALLYGATE_DATAPLANE_CONFIG_FILE=str(config),
        TALLYGATE_DATAPLANE_PORT=str(port),
        TALLYGATE_DATAPLANE_ALLOW_PRIVATE_UPSTREAMS="true",
    ):
        yield url


@pytest.fixture
def client(gateway: str) -> Iterator[openai.OpenAI]:
    with openai.OpenAI(base_url=f"{gateway}/v1", api_key="unused", max_retries=0) as client:
        yield client


def stats(provider: str) -> dict[str, int]:
    counters: dict[str, int] = httpx2.get(f"{provider}/fake/stats", trust_env=False).json()
    return counters


def test_chat(client: openai.OpenAI) -> None:
    answer = client.chat.completions.create(model="chat-default", messages=HELLO)
    assert answer.choices[0].message.content
    assert answer.choices[0].finish_reason == "stop"
    assert answer.usage is not None
    assert answer.usage.completion_tokens == 20


def test_chat_stream(client: openai.OpenAI) -> None:
    stream = client.chat.completions.create(
        model="chat-default",
        messages=HELLO,
        stream=True,
        stream_options={"include_usage": True},
    )
    chunks = list(stream)
    words = "".join(choice.delta.content or "" for chunk in chunks for choice in chunk.choices)
    assert len(words.split()) == 20
    assert chunks[-1].usage is not None
    assert chunks[-1].usage.completion_tokens == 20


def test_the_streaming_helper(client: openai.OpenAI) -> None:
    """It puts the chunks back together and is stricter about them than a plain loop."""
    with client.chat.completions.stream(model="chat-default", messages=HELLO) as stream:
        for _ in stream:
            pass
        answer = stream.get_final_completion()
    assert answer.choices[0].message.content
    assert answer.choices[0].finish_reason == "stop"


@pytest.mark.anyio
async def test_the_async_client(gateway: str) -> None:
    async with openai.AsyncOpenAI(
        base_url=f"{gateway}/v1", api_key="unused", max_retries=0
    ) as client:
        stream = await client.chat.completions.create(
            model="chat-default", messages=HELLO, stream=True
        )
        assert len([chunk async for chunk in stream]) > 20


def test_embeddings(client: openai.OpenAI) -> None:
    for encoding in ("float", "base64"):
        answer = client.embeddings.create(
            model="embeddings-default",
            input=["one", "two"],
            dimensions=8,
            encoding_format="float" if encoding == "float" else "base64",
        )
        assert len(answer.data) == 2
    by_default = client.embeddings.create(model="embeddings-default", input="one", dimensions=8)
    assert len(by_default.data[0].embedding) == 8
    assert all(isinstance(number, float) for number in by_default.data[0].embedding)


def test_models(client: openai.OpenAI) -> None:
    assert {"chat-default", "embeddings-default"} <= {model.id for model in client.models.list()}


# Errors


def test_a_bad_request_is_explained(client: openai.OpenAI) -> None:
    prompt = "please do not repeat this"
    with pytest.raises(openai.BadRequestError) as caught:
        client.chat.completions.create(
            model="chat-default",
            messages=[{"role": "user", "content": [{"type": "text", "text": prompt}]}],
            extra_body={"temperature": "warm"},
        )
    assert caught.value.param == "temperature"
    assert prompt not in str(caught.value)
    assert re.fullmatch(r"[0-9a-f-]{36}", caught.value.request_id or "")


@pytest.mark.parametrize("stream", [False, True])
def test_errors_become_the_usual_exceptions(client: openai.OpenAI, stream: bool) -> None:
    for model, expected, status in [
        ("no-such-model", openai.NotFoundError, 404),
        ("rate-limited", openai.RateLimitError, 429),
        ("down", openai.InternalServerError, 502),
        ("never-starts", openai.InternalServerError, 504),
    ]:
        if model == "never-starts" and not stream:
            continue
        with pytest.raises(expected) as caught:
            client.chat.completions.create(model=model, messages=HELLO, stream=stream)
        assert caught.value.status_code == status


@pytest.mark.parametrize("model", ["stalls", "breaks"])
def test_a_stream_that_fails_raises_after_its_first_words(
    client: openai.OpenAI, model: str
) -> None:
    chunks = client.chat.completions.create(model=model, messages=HELLO, stream=True)
    for _ in range(3):
        next(chunks)
    with pytest.raises(openai.APIError) as caught:
        list(chunks)
    assert caught.value.code == ("upstream_timeout" if model == "stalls" else "upstream_error")


# Clients that leave


def test_closing_a_stream_cancels_the_request_to_the_provider(
    client: openai.OpenAI, provider: str
) -> None:
    before = stats(provider)["cancelled"]
    with client.chat.completions.create(model="endless", messages=HELLO, stream=True) as stream:
        next(iter(stream))
        assert stats(provider)["active"] == 1
    eventually(lambda: stats(provider)["cancelled"] == before + 1)
    assert stats(provider)["active"] == 0


@pytest.mark.parametrize("stream", [False, True])
def test_giving_up_cancels_the_request_to_the_provider(
    client: openai.OpenAI, provider: str, stream: bool
) -> None:
    before = stats(provider)["cancelled"]
    with pytest.raises(openai.APITimeoutError):
        client.with_options(timeout=0.5).chat.completions.create(
            model="slow", messages=HELLO, stream=stream
        )
    eventually(lambda: stats(provider)["cancelled"] == before + 1)
    assert stats(provider)["active"] == 0


# Claude, for a program that only knows OpenAI

WEATHER: ChatCompletionFunctionToolParam = {
    "type": "function",
    "function": {
        "name": "weather",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
    },
}


def test_a_tool_loop_with_claude(client: openai.OpenAI) -> None:
    messages: list[ChatCompletionMessageParam] = [*HELLO]
    first = client.chat.completions.with_raw_response.create(
        model="claude", messages=messages, tools=[WEATHER], temperature=0.7
    )
    assert first.headers["x-tallygate-dropped-params"] == "temperature"
    said = first.parse().choices[0].message
    assert said.tool_calls is not None
    call = said.tool_calls[0]
    assert call.type == "function"
    assert json.loads(call.function.arguments) == {"city": "fake"}
    messages.append(cast("ChatCompletionMessageParam", said.model_dump(exclude_unset=True)))
    messages.append({"role": "tool", "tool_call_id": call.id, "content": "sunny"})
    second = client.chat.completions.create(model="claude", messages=messages, tools=[WEATHER])
    assert second.choices[0].finish_reason == "stop"


def test_a_tool_loop_with_claude_that_streams(client: openai.OpenAI) -> None:
    """The SDK puts the pieces together, and has to keep the field that it does not know."""
    messages: list[ChatCompletionMessageParam] = [*HELLO]
    with client.chat.completions.stream(
        model="claude", messages=messages, tools=[WEATHER]
    ) as stream:
        said = stream.get_final_completion().choices[0].message
    assert said.tool_calls is not None
    assert json.loads(said.tool_calls[0].function.arguments) == {"city": "fake"}
    returned = said.to_dict()
    assert "anthropic_content" in returned
    messages.append(cast("ChatCompletionMessageParam", returned))
    messages.append({"role": "tool", "tool_call_id": said.tool_calls[0].id, "content": "sunny"})
    second = client.chat.completions.create(model="claude", messages=messages, tools=[WEATHER])
    assert second.choices[0].finish_reason == "stop"


def test_a_forced_tool_choice_is_refused(client: openai.OpenAI) -> None:
    with pytest.raises(openai.BadRequestError) as caught:
        client.chat.completions.create(
            model="claude", messages=HELLO, tools=[WEATHER], tool_choice="required"
        )
    assert caught.value.param == "tool_choice"
