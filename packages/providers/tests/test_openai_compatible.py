"""Servers that speak almost the OpenAI format."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from pydantic_core import to_json

from tallygate.core.errors import InvalidRequestError, UpstreamError
from tallygate.core.openai.chat import ChatCompletion
from tallygate.providers.openai_compatible import (
    OllamaAdapter,
    OpenAICompatibleAdapter,
    VLLMAdapter,
)
from tallygate.providers.param_support import Handling, apply_support
from tallygate.providers.registry import adapter_type
from tallygate.providers.sse import DONE, encode
from tallygate.testing.golden import golden_files
from tallygate.testing.upstream import (
    DEPLOYMENT,
    NOW,
    CannedClient,
    Streamed,
    adapter,
    chat_request,
    streamed,
)

if TYPE_CHECKING:
    from pydantic import JsonValue

pytestmark = pytest.mark.anyio

FILES = golden_files("openai")
TOOL: JsonValue = {"type": "function", "function": {"name": "weather"}}


async def answer(body: JsonValue) -> ChatCompletion:
    compatible = adapter(OpenAICompatibleAdapter, CannedClient.json(body))
    result = await compatible.chat(chat_request(), DEPLOYMENT, size=0)
    completion = ChatCompletion.model_validate_json(result.body)
    assert completion.usage == result.usage
    return completion


async def stream(*chunks: JsonValue, end: bytes = DONE) -> Streamed:
    data = b"".join(encode(json.dumps(chunk).encode()) for chunk in chunks)
    compatible = adapter(OpenAICompatibleAdapter, CannedClient.events(data + end))
    return await streamed(compatible, chat_request())


def test_they_are_installed() -> None:
    names = {"openai_compatible", "vllm", "ollama", "fake"}
    assert {adapter_type(name) for name in names} == {
        OpenAICompatibleAdapter,
        VLLMAdapter,
        OllamaAdapter,
    }


@pytest.mark.parametrize("name", ["chat-default-response", "chat-functions-response"])
async def test_a_correct_answer_is_not_touched(name: str) -> None:
    body = json.dumps(FILES[name].body, indent=3).encode()
    result = await adapter(OpenAICompatibleAdapter, CannedClient(body)).chat(
        chat_request(), DEPLOYMENT, size=0
    )
    assert result.body == body


async def test_the_developer_role_becomes_system() -> None:
    client = CannedClient.json(FILES["chat-default-response"].body)
    asked = chat_request(
        {"role": "developer", "content": "be brief", "name": "x"}, {"role": "user", "content": "a"}
    )
    await adapter(OpenAICompatibleAdapter, client).chat(asked, DEPLOYMENT, size=0)
    messages = client.last_body["messages"]
    assert isinstance(messages, list)
    assert messages[0] == {"role": "system", "content": "be brief", "name": "x"}


async def test_no_credential_is_fine() -> None:
    client = CannedClient.json(FILES["chat-default-response"].body)
    compatible = adapter(OpenAICompatibleAdapter, client, credential="")
    await compatible.chat(chat_request(), DEPLOYMENT, size=0)
    assert "Authorization" not in client.requests[0].headers


async def test_missing_fields_are_filled_in() -> None:
    completion = await answer(
        {
            "choices": [{"message": {"content": "hi", "reasoning": "hm"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        }
    )
    assert completion.object == "chat.completion"
    assert completion.created == NOW.timestamp()
    choice = completion.choices[0]
    assert (choice.index, choice.finish_reason, choice.message.content) == (0, "stop", "hi")
    assert choice.message.__pydantic_extra__ == {"reasoning": "hm"}
    assert completion.usage is not None
    assert completion.usage.total_tokens == 5


async def test_tool_calls_are_filled_in() -> None:
    call: JsonValue = {"function": {"name": "weather", "arguments": {"city": "Bonn"}}}
    completion = await answer({"choices": [{"message": {"tool_calls": [call]}}]})
    assert completion.choices[0].finish_reason == "tool_calls"
    calls = completion.choices[0].message.tool_calls
    assert calls is not None
    assert calls[0].model_dump() == {
        "id": "call_0",
        "type": "function",
        "function": {"name": "weather", "arguments": '{"city":"Bonn"}'},
    }


async def test_a_usage_report_that_makes_no_sense_is_left_out() -> None:
    """Half of one would look like an answer that cost less than it did."""
    body: JsonValue = {
        "choices": [{"message": {"content": "hi"}}],
        "usage": {"prompt_tokens": 3, "completion_tokens": None},
    }
    assert (await answer(body)).usage is None


@pytest.mark.parametrize(
    "body", [{}, {"choices": []}, {"choices": 5}, {"choices": [{"message": 5}]}, [1]]
)
async def test_what_cannot_be_repaired_is_an_error(body: JsonValue) -> None:
    with pytest.raises(UpstreamError, match="cannot read"):
        await answer(body)


async def test_a_stream_is_repaired() -> None:
    result = await stream(
        {"choices": [{"delta": {"role": "assistant", "content": "hi"}}]},
        {"choices": [{"delta": {"tool_calls": [{"id": "a", "function": {"arguments": {}}}]}}]},
        {"choices": [{"finish_reason": "tool_calls"}]},
        {"usage": {"prompt_tokens": 3, "completion_tokens": 2}},
    )
    fields: JsonValue = {
        "object": "chat.completion.chunk",
        "id": "chatcmpl-unknown",
        "created": int(NOW.timestamp()),
        "model": "unknown",
    }
    assert isinstance(fields, dict)
    call: JsonValue = {"index": 0, "id": "a", "function": {"arguments": "{}"}}
    choices: list[JsonValue] = [
        {"index": 0, "delta": {"role": "assistant", "content": "hi"}},
        {"index": 0, "delta": {"tool_calls": [call]}},
        {"index": 0, "delta": {}, "finish_reason": "tool_calls"},
    ]
    assert result.chunks == [{**fields, "choices": [choice]} for choice in choices]
    assert result.usage is not None
    assert result.usage.total_tokens == 5


async def test_a_stream_may_end_without_saying_so_once_it_has_finished() -> None:
    finish: JsonValue = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
    assert len((await stream(finish, end=b"")).chunks) == 1
    with pytest.raises(UpstreamError, match="too early"):
        await stream({"choices": [{"delta": {"content": "hi"}}]}, end=b"")


async def test_the_end_is_noticed_beside_an_ordinary_choice() -> None:
    """With `n`, one choice can finish in a chunk where another goes on."""
    fields: dict[str, JsonValue] = {
        "id": "c",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "m",
    }
    text: JsonValue = {"index": 0, "delta": {"content": "a"}, "finish_reason": None}
    end: JsonValue = {"index": 1, "delta": {}, "finish_reason": "stop"}
    chunks = [{**fields, "choices": [text]}, {**fields, "choices": [text, end]}]
    client = CannedClient.events(*(encode(to_json(chunk)) for chunk in chunks))
    result = await streamed(adapter(OpenAICompatibleAdapter, client), chat_request())
    assert result.chunks == chunks


async def test_an_error_in_a_stream_is_not_repaired() -> None:
    """vLLM and Ollama both report one like this, and then end the stream as usual."""
    with pytest.raises(UpstreamError, match="rate limit"):
        await stream({"error": {"message": "m", "type": "t", "code": 429}})
    with pytest.raises(UpstreamError, match="cannot read"):
        await stream({"detail": "something else"})


async def test_what_ollama_ignores_is_not_ignored_here() -> None:
    support = OllamaAdapter.param_support
    with pytest.raises(InvalidRequestError, match="forced"):
        apply_support(chat_request(tools=[TOOL], tool_choice="required"), support)
    with pytest.raises(InvalidRequestError, match="'n'"):
        apply_support(chat_request(n=2), support)
    with pytest.raises(InvalidRequestError, match="'tool_choice'"):
        apply_support(chat_request(tools=[TOOL], tool_choice="none"), support)
    asked = chat_request(tools=[TOOL], tool_choice="auto", user="u", seed=1)
    assert apply_support(asked, support)[1] == ["user"]
    allowed = support.override({"forced_tool_choice": Handling.ALLOW})
    asked = chat_request(tools=[TOOL], tool_choice="required")
    assert apply_support(asked, allowed) == (asked, [])


async def test_vllm_takes_almost_everything() -> None:
    asked = chat_request(tools=[TOOL], tool_choice="required", n=2, min_p=0.1, user="u")
    assert apply_support(asked, VLLMAdapter.param_support)[1] == ["user"]
