"""Claude models behind the gateway. The fake provider refuses what current models refuse."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from tallygate.core.openai.chat import ChatCompletionChunk
from tallygate.dataplane.app import DROPPED_PARAMS
from tallygate.providers.sse import SSEDecoder

if TYPE_CHECKING:
    import httpx2
    from pydantic import JsonValue

    from tallygate.testing.fake_provider.app import FakeProvider

CHAT = "/v1/chat/completions"

type Json = dict[str, JsonValue]


def user(content: str) -> Json:
    return {"role": "user", "content": content}


def tool(name: str, *arguments: str) -> Json:
    properties: Json = {argument: {"type": "string"} for argument in arguments}
    parameters: Json = {"type": "object", "properties": properties}
    return {"type": "function", "function": {"name": name, "parameters": parameters}}


TOOLS: JsonValue = [tool("weather", "city"), tool("now")]
NOW: JsonValue = {"type": "function", "function": {"name": "now"}}


def ask(client: httpx2.Client, body: Json, *, stream: bool) -> Json:
    """The first choice, with the message put together if it came in pieces."""
    if not stream:
        response = client.post(CHAT, json=body)
        assert response.status_code == 200, response.text
        choice: Json = response.json()["choices"][0]
        return choice
    response = client.post(CHAT, json={**body, "stream": True})
    assert response.status_code == 200, response.text
    *events, done = SSEDecoder().feed(response.content)
    assert done.data == b"[DONE]"
    message: Json = {"role": "assistant", "content": ""}
    calls: list[Json] = []
    finish = None
    for event in events:
        for part in ChatCompletionChunk.model_validate_json(event.data).choices:
            finish = part.finish_reason or finish
            delta = part.delta
            message["content"] = f"{message['content']}{delta.content or ''}"
            message |= delta.__pydantic_extra__
            for piece in delta.tool_calls or []:
                assert piece.function is not None
                if piece.index == len(calls):
                    function: Json = {"name": piece.function.name, "arguments": ""}
                    calls.append({"id": piece.id, "type": piece.type, "function": function})
                changed = calls[piece.index]["function"]
                assert isinstance(changed, dict)
                changed["arguments"] = f"{changed['arguments']}{piece.function.arguments or ''}"
    if calls:
        message["tool_calls"] = list(calls)
    return {"message": message, "finish_reason": finish}


@pytest.mark.parametrize("stream", [False, True])
def test_an_ordinary_request_with_temperature(client: httpx2.Client, stream: bool) -> None:
    """The fake provider answers 400 to `temperature`, as every current Claude model does."""
    body: Json = {"model": "claude", "messages": [user("hi")], "temperature": 0.7}
    response = client.post(CHAT, json={**body, "stream": stream})
    assert response.status_code == 200
    assert response.headers[DROPPED_PARAMS] == "temperature"


@pytest.mark.parametrize("stream", [False, True])
def test_a_tool_loop(client: httpx2.Client, provider: FakeProvider, stream: bool) -> None:
    """Three turns. The fake provider refuses thinking that comes back in another conversation."""
    messages: list[JsonValue] = [{"role": "system", "content": "be brief"}, user("Weather?")]
    body: Json = {"model": "claude-tools", "messages": messages, "tools": TOOLS}
    for turn in range(2):
        choice = ask(client, body, stream=stream)
        assert choice["finish_reason"] == "tool_calls"
        said = choice["message"]
        assert isinstance(said, dict)
        calls = said["tool_calls"]
        assert isinstance(calls, list)
        assert [call["function"] for call in calls if isinstance(call, dict)] == [
            {"name": "weather", "arguments": '{"city":"fake"}'},
            {"name": "now", "arguments": "{}"},
        ]
        messages.append(said)
        for call in calls:
            assert isinstance(call, dict)
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": "ok"})
        choice = ask(client, body, stream=stream)
        assert choice["finish_reason"] == "stop"
        messages += [choice["message"], {"role": "system", "content": f"rule {turn}"}]
        messages.append(user("And tomorrow?"))
    assert provider.last_request is not None
    received = json.dumps(provider.last_request.body["messages"])
    assert received.count('"signature"') == 3


@pytest.mark.parametrize("stream", [False, True])
def test_a_tool_loop_without_the_thinking(client: httpx2.Client, stream: bool) -> None:
    """For clients that drop fields they do not know."""
    messages: list[JsonValue] = [user("Weather?")]
    body: Json = {"model": "claude-tools", "messages": messages, "tools": TOOLS}
    said = ask(client, body, stream=stream)["message"]
    assert isinstance(said, dict)
    assert said.pop("anthropic_content")
    messages.append(said)
    calls = said["tool_calls"]
    assert isinstance(calls, list)
    messages += [
        {"role": "tool", "tool_call_id": call["id"], "content": "ok"}
        for call in calls
        if isinstance(call, dict)
    ]
    assert ask(client, body, stream=stream)["finish_reason"] == "stop"


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("fields", "param"),
    [
        ({"tools": TOOLS, "tool_choice": "required"}, "tool_choice"),
        ({"tools": TOOLS, "tool_choice": NOW}, "tool_choice"),
        ({"messages": [user("hi"), {"role": "assistant", "content": "It is"}]}, "messages"),
    ],
)
def test_what_claude_does_not_do_is_a_clear_error(
    client: httpx2.Client, provider: FakeProvider, fields: Json, param: str, stream: bool
) -> None:
    body: Json = {"model": "claude", "messages": [user("hi")], "stream": stream, **fields}
    response = client.post(CHAT, json=body)
    assert response.status_code == 400
    assert response.json()["error"]["param"] == param
    assert response.json()["error"]["message"].startswith("This model ")
    assert provider.stats.requests == 0


@pytest.mark.parametrize("stream", [False, True])
def test_the_provider_explains_what_it_refuses(client: httpx2.Client, stream: bool) -> None:
    """If a deployment allows something that the model does not take after all."""
    body: Json = {
        "model": "claude-forced",
        "messages": [user("hi")],
        "tools": TOOLS,
        "tool_choice": "required",
        "stream": stream,
    }
    response = client.post(CHAT, json=body)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "upstream_bad_request"
    assert "tool_choice" in response.json()["error"]["message"]


def test_a_stream_that_breaks(client: httpx2.Client) -> None:
    body: Json = {"model": "claude-breaks", "messages": [user("hi")], "stream": True}
    events = SSEDecoder().feed(client.post(CHAT, json=body).content)
    assert json.loads(events[-1].data)["error"]["code"] == "upstream_overloaded"
