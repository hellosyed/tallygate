"""The adapters against the real APIs.

These cost money, a few cents for all of them, so they run at night and when somebody asks for
them with `just live`. Without a provider's key its tests are skipped.
"""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING

import pytest

from tallygate.core.clock import SystemClock
from tallygate.core.errors import ErrorClass, InvalidRequestError, UpstreamError
from tallygate.core.openai.chat import ChatCompletion, ChatCompletionRequest
from tallygate.providers.adapter import Deployment, Endpoint
from tallygate.providers.http import Timeouts
from tallygate.providers.httpcore_client import HttpcoreClient
from tallygate.providers.param_support import Handling, apply_support
from tallygate.providers.registry import adapter_type
from tallygate.testing.upstream import Streamed, streamed

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from pydantic import JsonValue

    from tallygate.providers.adapter import ProviderAdapter

pytestmark = [pytest.mark.live, pytest.mark.anyio]

type Json = dict[str, JsonValue]

KEYS = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}
MODELS = {
    "anthropic": os.environ.get("TALLYGATE_LIVE_ANTHROPIC_MODEL") or "claude-haiku-5-5",
    "openai": os.environ.get("TALLYGATE_LIVE_OPENAI_MODEL") or "gpt-6-luna",
}
TIMEOUTS = Timeouts(connect=10, first_byte=60, idle=60, total=120)
CITY: Json = {
    "type": "object",
    "properties": {"city": {"type": "string"}},
    "required": ["city"],
    "additionalProperties": False,
}
WEATHER: Json = {
    "type": "function",
    "function": {"name": "get_weather", "description": "The weather now", "parameters": CITY},
}
QUESTION: Json = {
    "role": "user",
    "content": "Think about which is further north, Bonn or Rome. Then use the tool to look up "
    "the weather in that city, and tell me about it.",
}


@pytest.fixture(params=["anthropic", "openai"])
def provider(request: pytest.FixtureRequest) -> str:
    name: str = request.param
    return name


@pytest.fixture
async def live(provider: str) -> AsyncIterator[ProviderAdapter]:
    key = os.environ.get(KEYS[provider])
    if not key:
        pytest.skip(f"{KEYS[provider]} is not set")
    kind = adapter_type(provider)
    assert kind.default_base_url is not None
    client = HttpcoreClient()
    endpoint = Endpoint(name=provider, base_url=kind.default_base_url, credential=key)
    yield kind(endpoint, client, SystemClock())
    await client.aclose()


def only(name: str) -> pytest.MarkDecorator:
    return pytest.mark.parametrize("provider", [name], indirect=True)


async def ask(
    live: ProviderAdapter, provider: str, *messages: JsonValue, **fields: JsonValue
) -> Json:
    """The first choice, with the message put together if it came in pieces."""
    asked = ChatCompletionRequest.model_validate(
        {"model": "m", "messages": list(messages), "max_completion_tokens": 1500, **fields}
    )
    asked, _ = apply_support(asked, live.param_support)
    deployment = Deployment(model=MODELS[provider], timeouts=TIMEOUTS)
    if asked.stream:
        result = await streamed(live, asked, deployment=deployment)
        assert result.usage is not None
        assert result.usage.completion_tokens > 0
        return put_together(result)
    answer = await live.chat(asked, deployment, size=0)
    assert ChatCompletion.model_validate_json(answer.body).usage == answer.usage
    assert answer.usage is not None
    choice: Json = json.loads(answer.body)["choices"][0]
    return choice


def put_together(result: Streamed) -> Json:
    message: Json = {"role": "assistant"}
    text, finish = "", None
    calls: dict[int, dict[str, str]] = {}
    for chunk in json.loads(json.dumps(result.chunks)):
        for choice in chunk["choices"]:
            finish = choice["finish_reason"] or finish
            delta = choice["delta"]
            text += delta.get("content") or ""
            if "anthropic_content" in delta:
                message["anthropic_content"] = delta["anthropic_content"]
            for piece in delta.get("tool_calls") or []:
                call = calls.setdefault(piece["index"], {"id": "", "name": "", "arguments": ""})
                call["id"] += piece.get("id") or ""
                call["name"] += piece["function"].get("name") or ""
                call["arguments"] += piece["function"].get("arguments") or ""
    message["content"] = text or None
    if calls:
        message["tool_calls"] = [
            {
                "id": call["id"],
                "type": "function",
                "function": {"name": call["name"], "arguments": call["arguments"]},
            }
            for call in calls.values()
        ]
    return {"message": message, "finish_reason": finish}


@pytest.mark.parametrize("stream", [False, True])
async def test_an_ordinary_question(live: ProviderAdapter, provider: str, stream: bool) -> None:
    """With `temperature`, which adapters leave out where the provider refuses it."""
    fields: Json = {"temperature": 1, "stream": stream}
    question: Json = {"role": "user", "content": "What is the capital of France? One word."}
    choice = await ask(live, provider, question, **fields)
    message = choice["message"]
    assert isinstance(message, dict)
    assert "Paris" in str(message["content"])
    assert choice["finish_reason"] == "stop"


@pytest.mark.parametrize("keep_thinking", [True, False])
@pytest.mark.parametrize("stream", [False, True])
async def test_a_tool_loop(
    live: ProviderAdapter, provider: str, stream: bool, keep_thinking: bool
) -> None:
    """Two turns, with thinking on. Without the thinking, Claude must accept the results too."""
    fields: Json = {"tools": [WEATHER], "stream": stream}
    if provider == "anthropic":
        fields["reasoning_effort"] = "high"
    choice = await ask(live, provider, QUESTION, **fields)
    assert choice["finish_reason"] == "tool_calls"
    message = choice["message"]
    assert isinstance(message, dict)
    calls = message["tool_calls"]
    assert isinstance(calls, list)
    call = calls[0]
    assert isinstance(call, dict)
    assert isinstance(call["function"], dict)
    assert json.loads(str(call["function"]["arguments"])) == {"city": "Bonn"}
    if provider == "anthropic":
        # Otherwise this shows nothing about thinking.
        assert "anthropic_content" in message
        if not keep_thinking:
            del message["anthropic_content"]
    results: list[JsonValue] = [
        {"role": "tool", "tool_call_id": call["id"], "content": "12 degrees and rain"}
        for call in calls
        if isinstance(call, dict)
    ]
    choice = await ask(live, provider, QUESTION, message, *results, **fields)
    assert choice["finish_reason"] == "stop"
    message = choice["message"]
    assert isinstance(message, dict)
    assert "12" in str(message["content"])


async def test_the_list_of_models(live: ProviderAdapter, provider: str) -> None:
    assert MODELS[provider] in await live.list_models(TIMEOUTS)


@only("anthropic")
async def test_what_claude_refuses(live: ProviderAdapter, provider: str) -> None:
    """The fake provider refuses this as well. If the real one changes, that has to change."""
    prefill: Json = {"role": "assistant", "content": "It is"}
    with pytest.raises(InvalidRequestError):
        await ask(live, provider, QUESTION, prefill)
    support = live.param_support.override(
        {"prefill": Handling.ALLOW, "temperature": Handling.ALLOW}
    )
    deployment = Deployment(model=MODELS[provider], timeouts=TIMEOUTS, max_output_tokens=50)
    for changes in ({"messages": [QUESTION, prefill]}, {"temperature": 0.5}):
        fields: Json = {"model": "m", "messages": [QUESTION], **changes}  # type: ignore[dict-item]
        asked, dropped = apply_support(ChatCompletionRequest.model_validate(fields), support)
        assert dropped == []
        with pytest.raises(UpstreamError) as caught:
            await live.chat(asked, deployment, size=0)
        assert caught.value.error_class is ErrorClass.BAD_REQUEST
