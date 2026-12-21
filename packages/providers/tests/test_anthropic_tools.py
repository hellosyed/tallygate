"""Tools through the adapter for Anthropic, in both directions."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from tallygate.core.errors import InvalidRequestError
from tallygate.core.openai.chat import ChatCompletion
from tallygate.providers.anthropic.adapter import AnthropicAdapter
from tallygate.testing.upstream import DEPLOYMENT, CannedClient, adapter, chat_request

if TYPE_CHECKING:
    from pydantic import JsonValue

pytestmark = pytest.mark.anyio

type Json = dict[str, JsonValue]

ASK: Json = {"role": "user", "content": "Weather in Bonn and Rome?"}
CITY: Json = {
    "type": "object",
    "properties": {"city": {"type": "string"}},
    "required": ["city"],
}
WEATHER: Json = {
    "type": "function",
    "function": {"name": "weather", "description": "Now", "parameters": CITY},
}
THINKING: Json = {"type": "thinking", "thinking": "", "signature": "sig"}


def use(call_id: str, city: str) -> Json:
    return {"type": "tool_use", "id": call_id, "name": "weather", "input": {"city": city}}


def call(call_id: str, arguments: str) -> Json:
    function: Json = {"name": "weather", "arguments": arguments}
    return {"id": call_id, "type": "function", "function": function}


def result(call_id: str, content: JsonValue) -> Json:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def message(*content: JsonValue, stop_reason: str = "tool_use") -> Json:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-x",
        "content": list(content),
        "stop_reason": stop_reason,
        "usage": {"input_tokens": 3, "output_tokens": 2},
    }


async def exchange(answer: Json, *messages: JsonValue, **fields: JsonValue) -> tuple[Json, Json]:
    """The body that Anthropic receives, and the message that the caller gets."""
    client = CannedClient.json(answer)
    asked = chat_request(*messages, **fields)
    raw = await adapter(AnthropicAdapter, client).chat(asked, DEPLOYMENT, size=0)
    ChatCompletion.model_validate_json(raw.body)
    return client.last_body, json.loads(raw.body)["choices"][0]


async def sent(*messages: JsonValue, **fields: JsonValue) -> Json:
    return (await exchange(message({"type": "text", "text": "ok"}), *messages, **fields))[0]


# The round trip


async def test_a_tool_call_round_trip() -> None:
    """Two calls at once, their results, and the answer."""
    preamble: Json = {"type": "text", "text": "Let me look."}
    body, choice = await exchange(
        message(preamble, use("toolu_1", "Bonn"), use("toolu_2", "Rome")), ASK, tools=[WEATHER]
    )
    assert body["tools"] == [{"name": "weather", "description": "Now", "input_schema": CITY}]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"] == {
        "role": "assistant",
        "content": "Let me look.",
        "refusal": None,
        "tool_calls": [call("toolu_1", '{"city":"Bonn"}'), call("toolu_2", '{"city":"Rome"}')],
    }

    said = choice["message"]
    body, choice = await exchange(
        message({"type": "text", "text": "Both sunny."}, stop_reason="end_turn"),
        ASK,
        said,
        result("toolu_1", "sunny"),
        result("toolu_2", [{"type": "text", "text": "sunny too"}]),
        tools=[WEATHER],
    )
    results: JsonValue = [
        {
            "type": "tool_result",
            "tool_use_id": "toolu_1",
            "content": [{"type": "text", "text": "sunny"}],
        },
        {
            "type": "tool_result",
            "tool_use_id": "toolu_2",
            "content": [{"type": "text", "text": "sunny too"}],
        },
    ]
    assert body["messages"] == [
        ASK,
        {
            "role": "assistant",
            "content": [preamble, use("toolu_1", "Bonn"), use("toolu_2", "Rome")],
        },
        {"role": "user", "content": results},
    ]
    assert choice["finish_reason"] == "stop"


async def test_thinking_goes_back_to_claude() -> None:
    """The caller only has to return the message as it is, unknown fields included."""
    content: list[JsonValue] = [
        THINKING,
        {"type": "text", "text": "Hm."},
        {"type": "redacted_thinking", "data": "xyz"},
        use("toolu_1", "Bonn"),
    ]
    _, choice = await exchange(message(*content), ASK, tools=[WEATHER])
    said = choice["message"]
    assert isinstance(said, dict)
    assert said["anthropic_content"] == content
    body = await sent(ASK, said, result("toolu_1", "sunny"), tools=[WEATHER])
    messages = body["messages"]
    assert isinstance(messages, list)
    assert messages[1] == {"role": "assistant", "content": content}


@pytest.mark.parametrize(
    "change",
    [
        {"content": "Something else."},
        {"tool_calls": [call("toolu_1", '{"city": "Paris"}')]},
        {"tool_calls": []},
        {"anthropic_content": "nonsense"},
        {"anthropic_content": [{"type": "document"}]},
    ],
)
async def test_thinking_is_left_out_if_the_message_was_edited(change: Json) -> None:
    """It belongs to what Claude really said."""
    _, choice = await exchange(message(THINKING, use("toolu_1", "Bonn")), ASK, tools=[WEATHER])
    said = choice["message"]
    assert isinstance(said, dict)
    body = await sent(ASK, {**said, **change}, result("toolu_1", "sunny"), tools=[WEATHER])
    assert "thinking" not in json.dumps(body)
    assert "anthropic_content" not in json.dumps(body)


async def test_arguments_may_be_written_differently() -> None:
    """Some clients read the arguments and write them again."""
    _, choice = await exchange(message(THINKING, use("toolu_1", "Bonn")), ASK, tools=[WEATHER])
    said = choice["message"]
    assert isinstance(said, dict)
    said["tool_calls"] = [call("toolu_1", '{ "city" : "Bonn" }')]
    body = await sent(ASK, said, result("toolu_1", "sunny"), tools=[WEATHER])
    assert '"thinking"' in json.dumps(body)


# Details


async def test_a_message_from_the_user_after_the_results() -> None:
    body = await sent(
        ASK,
        {"role": "assistant", "content": None, "tool_calls": [call("a", "{}")]},
        result("a", ""),
        {"role": "user", "content": "And now?"},
        tools=[WEATHER],
    )
    messages = body["messages"]
    assert isinstance(messages, list)
    assert messages[2:] == [
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a"}]},
        {"role": "user", "content": "And now?"},
    ]


async def test_calls_that_another_provider_made() -> None:
    """Their ids can have characters that Anthropic refuses."""
    body = await sent(
        ASK,
        {"role": "assistant", "tool_calls": [call("functions.weather:0", "")]},
        result("functions.weather:0", "sunny"),
        tools=[WEATHER],
    )
    assert json.dumps(body).count("functions_weather_0") == 2


@pytest.mark.parametrize("arguments", ["{", "[1]", "null", '{"a": NaN}'])
async def test_arguments_that_are_not_an_object(arguments: str) -> None:
    with pytest.raises(InvalidRequestError, match="JSON object") as caught:
        await sent(ASK, {"role": "assistant", "tool_calls": [call("a", arguments)]})
    assert caught.value.param == "messages[1].tool_calls[0].function.arguments"


async def test_tools_that_claude_does_not_have() -> None:
    custom: Json = {"type": "custom", "custom": {"name": "x"}}
    with pytest.raises(InvalidRequestError) as caught:
        await sent(ASK, tools=[WEATHER, custom])
    assert caught.value.param == "tools[1].type"
    with pytest.raises(InvalidRequestError) as caught:
        await sent(ASK, {"role": "assistant", "tool_calls": [{"id": "a", **custom}]})
    assert caught.value.param == "messages[1].tool_calls[0].type"


async def test_settings_of_a_tool() -> None:
    marker: JsonValue = {"type": "ephemeral"}
    bare: Json = {"type": "function", "function": {"name": "now", "strict": False}}
    strict: Json = {"name": "weather", "parameters": CITY, "strict": True}
    tool: Json = {"type": "function", "function": strict, "cache_control": marker}
    body = await sent(ASK, tools=[bare, tool])
    assert body["tools"] == [
        {"name": "now", "input_schema": {"type": "object"}},
        {"name": "weather", "input_schema": CITY, "strict": True, "cache_control": marker},
    ]


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, None),
        ({"tool_choice": "auto"}, {"type": "auto"}),
        ({"tool_choice": "none"}, {"type": "none"}),
        ({"tool_choice": "required"}, {"type": "any"}),
        (
            {"tool_choice": {"type": "function", "function": {"name": "weather"}}},
            {"type": "tool", "name": "weather"},
        ),
        ({"parallel_tool_calls": True}, None),
        ({"parallel_tool_calls": False}, {"type": "auto", "disable_parallel_tool_use": True}),
        (
            {"parallel_tool_calls": False, "tool_choice": "required"},
            {"type": "any", "disable_parallel_tool_use": True},
        ),
        ({"parallel_tool_calls": False, "tool_choice": "none"}, {"type": "none"}),
    ],
)
async def test_tool_choice(fields: Json, expected: JsonValue) -> None:
    assert (await sent(ASK, tools=[WEATHER], **fields)).get("tool_choice") == expected
    assert "tool_choice" not in await sent(ASK, **fields)


@pytest.mark.parametrize("choice", ["maybe", {"type": "allowed_tools", "allowed_tools": {}}])
async def test_a_tool_choice_that_claude_does_not_have(choice: JsonValue) -> None:
    with pytest.raises(InvalidRequestError) as caught:
        await sent(ASK, tools=[WEATHER], tool_choice=choice)
    assert caught.value.param == "tool_choice"
