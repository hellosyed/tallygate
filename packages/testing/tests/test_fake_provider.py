"""The fake provider over a real connection, in both wire formats."""

from __future__ import annotations

import base64
import json
import struct
import time
from typing import TYPE_CHECKING

import httpx2
import pytest

from tallygate.core.openai.chat import ChatCompletion, ChatCompletionChunk
from tallygate.core.openai.embeddings import EmbeddingResponse
from tallygate.core.openai.models import ModelList
from tallygate.testing.fake_provider.app import FakeProvider
from tallygate.testing.server import Slot, eventually, running

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pydantic import JsonValue

OPENAI = "/v1/chat/completions"
ANTHROPIC = "/v1/messages"


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider()


@pytest.fixture(scope="module")
def server() -> Iterator[tuple[Slot, str]]:
    slot = Slot()
    with running(slot) as url:
        yield slot, url


@pytest.fixture
def client(provider: FakeProvider, server: tuple[Slot, str]) -> Iterator[httpx2.Client]:
    slot, url = server
    slot.app = provider
    version = {"anthropic-version": "2026-10-21"}
    with httpx2.Client(base_url=url, trust_env=False, headers=version) as client:
        yield client


def chat(script: str = "", **more: JsonValue) -> dict[str, JsonValue]:
    messages: JsonValue = [{"role": "user", "content": "three short words"}]
    return {"model": f"fake/{script}", "messages": messages, "max_tokens": 100, **more}


def events(body: str) -> list[tuple[str | None, str]]:
    """Name and data of each event. Written out here so that no shared code checks itself."""
    found = []
    for block in body.removesuffix("\n\n").split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.split("\n"))
        found.append((lines.get("event"), lines["data"]))
    return found


# OpenAI


def test_a_chat_completion(client: httpx2.Client) -> None:
    response = client.post(OPENAI, json=chat("tokens=4"))
    assert response.status_code == 200
    answer = ChatCompletion.model_validate_json(response.content)
    assert answer.choices[0].message.content is not None
    assert len(answer.choices[0].message.content.split()) == 4
    assert answer.choices[0].finish_reason == "stop"
    assert answer.usage is not None
    assert (answer.usage.prompt_tokens, answer.usage.completion_tokens) == (3, 4)


def test_the_same_request_gets_the_same_answer(client: httpx2.Client) -> None:
    first, second = (client.post(OPENAI, json=chat("tokens=20")).json() for _ in range(2))
    assert first["choices"] == second["choices"]


@pytest.mark.parametrize("limit", ["max_tokens", "max_completion_tokens"])
def test_the_output_limit_is_respected(client: httpx2.Client, limit: str) -> None:
    request = {**chat("tokens=50"), "max_tokens": None, limit: 5}
    answer = client.post(OPENAI, json=request).json()
    assert answer["usage"]["completion_tokens"] == 5
    assert answer["choices"][0]["finish_reason"] == "length"


def test_a_chat_stream(client: httpx2.Client) -> None:
    whole = client.post(OPENAI, json=chat("tokens=4")).json()["choices"][0]["message"]["content"]
    response = client.post(OPENAI, json=chat("tokens=4", stream=True))
    assert response.headers["content-type"].startswith("text/event-stream")
    *data, done = [data for _, data in events(response.text)]
    chunks = [ChatCompletionChunk.model_validate_json(item) for item in data]
    assert done == "[DONE]"
    assert chunks[0].choices[0].delta.role == "assistant"
    assert "".join(chunk.choices[0].delta.content or "" for chunk in chunks) == whole
    assert chunks[-1].choices[0].finish_reason == "stop"
    assert all(chunk.usage is None for chunk in chunks)


def test_a_chat_stream_with_usage(client: httpx2.Client) -> None:
    request = chat("tokens=4", stream=True, stream_options={"include_usage": True})
    last = ChatCompletionChunk.model_validate_json(
        events(client.post(OPENAI, json=request).text)[-2][1]
    )
    assert last.choices == []
    assert last.usage is not None
    assert last.usage.completion_tokens == 4


def test_embeddings_as_numbers_and_as_base64(client: httpx2.Client) -> None:
    request = {"model": "fake/", "input": ["one", "two"], "dimensions": 3}
    numbers = client.post("/v1/embeddings", json=request)
    encoded = client.post("/v1/embeddings", json={**request, "encoding_format": "base64"}).json()
    parsed = EmbeddingResponse.model_validate_json(numbers.content)
    assert [item.index for item in parsed.data] == [0, 1]
    first = parsed.data[0].embedding
    assert first != parsed.data[1].embedding
    assert list(struct.unpack("<3f", base64.b64decode(encoded["data"][0]["embedding"]))) == first


def test_models(client: httpx2.Client) -> None:
    assert ModelList.model_validate_json(client.get("/v1/models").content).data


def test_a_malformed_request_is_refused(client: httpx2.Client) -> None:
    for body in (b"{", b"[]", b'{"model": "fake/"}', b'{"model": 5, "messages": []}'):
        response = client.post(OPENAI, content=body)
        assert response.status_code == 400
        assert response.json()["error"]["type"] == "invalid_request_error"


CITY: JsonValue = {"type": "object", "properties": {"city": {"type": "string"}}}


def test_a_tool_call(client: httpx2.Client) -> None:
    function: JsonValue = {"name": "weather", "parameters": CITY}
    request = chat("tokens=0,tools=5", tools=[{"type": "function", "function": function}])
    answer = client.post(OPENAI, json=request).json()["choices"][0]
    call = {"name": "weather", "arguments": '{"city":"fake"}'}
    expected = [{"id": "call_1_0", "type": "function", "function": call}]
    assert (answer["finish_reason"], answer["message"]["content"]) == ("tool_calls", None)
    assert answer["message"]["tool_calls"] == expected
    found = events(client.post(OPENAI, json={**request, "stream": True}).text)
    delta = json.loads(found[1][1])["choices"][0]["delta"]
    assert delta == {"tool_calls": [{"index": 0, **expected[0]}]}

    said = request["messages"]
    assert isinstance(said, list)
    said += [answer["message"], {"role": "tool", "tool_call_id": "call_1_0", "content": "sunny"}]
    assert client.post(OPENAI, json=request).json()["choices"][0]["finish_reason"] == "stop"


# Anthropic


def test_a_message(client: httpx2.Client) -> None:
    answer = client.post(ANTHROPIC, json=chat("tokens=4")).json()
    assert (answer["type"], answer["role"]) == ("message", "assistant")
    assert answer["content"][0]["type"] == "text"
    assert answer["stop_reason"] == "end_turn"
    assert answer["usage"] == {"input_tokens": 3, "output_tokens": 4}


def test_a_message_stream(client: httpx2.Client) -> None:
    whole = client.post(ANTHROPIC, json=chat("tokens=4")).json()["content"][0]["text"]
    found = events(client.post(ANTHROPIC, json=chat("tokens=4", stream=True)).text)
    names = [name for name, _ in found]
    assert names == [
        "message_start",
        "ping",
        "content_block_start",
        *["content_block_delta"] * 4,
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    data = [json.loads(data) for _, data in found]
    assert [item["type"] for item in data] == names
    assert "".join(item["delta"]["text"] for item in data[3:7]) == whole
    assert data[-2]["usage"] == {"output_tokens": 4}


def test_a_message_needs_an_output_limit(client: httpx2.Client) -> None:
    request = {key: value for key, value in chat().items() if key != "max_tokens"}
    response = client.post(ANTHROPIC, json=request)
    assert response.status_code == 400
    assert response.json()["type"] == "error"


TOOL: JsonValue = {"name": "weather", "input_schema": CITY}
USE: JsonValue = {
    "type": "tool_use",
    "id": "toolu_1_0",
    "name": "weather",
    "input": {"city": "fake"},
}
RESULT: JsonValue = {"type": "tool_result", "tool_use_id": "toolu_1_0", "content": "sunny"}


def test_thinking_and_a_tool_call(client: httpx2.Client) -> None:
    request = chat("tokens=2,tools=1,thinking=9", tools=[TOOL])
    answer = client.post(ANTHROPIC, json=request).json()
    assert [block["type"] for block in answer["content"]] == ["thinking", "text", "tool_use"]
    assert answer["content"][2] == USE
    assert answer["stop_reason"] == "tool_use"
    assert answer["usage"]["output_tokens"] == 11
    assert answer["usage"]["output_tokens_details"] == {"thinking_tokens": 9}

    found = [
        json.loads(data)
        for _, data in events(client.post(ANTHROPIC, json={**request, "stream": True}).text)
    ]
    pieces = [item["delta"] for item in found if item["type"] == "content_block_delta"]
    arguments = "".join(piece.get("partial_json", "") for piece in pieces)
    assert json.loads(arguments) == {"city": "fake"}
    assert {"type": "signature_delta", "signature": answer["content"][0]["signature"]} in pieces


def test_thinking_belongs_to_one_conversation(client: httpx2.Client) -> None:
    request = chat("thinking=9,tools=1", tools=[TOOL])
    answer = client.post(ANTHROPIC, json=request).json()
    said = request["messages"]
    assert isinstance(said, list)
    said += [
        {"role": "assistant", "content": answer["content"]},
        {"role": "user", "content": [RESULT]},
    ]
    assert client.post(ANTHROPIC, json=request).json()["stop_reason"] == "end_turn"
    refused = client.post(ANTHROPIC, json={**request, "system": "Now in German."})
    assert refused.status_code == 400
    assert "bound to a different conversation" in refused.json()["error"]["message"]


def user(content: JsonValue = "hi") -> JsonValue:
    return {"role": "user", "content": content}


def assistant(content: JsonValue = "hi") -> JsonValue:
    return {"role": "assistant", "content": content}


@pytest.mark.parametrize(
    ("fields", "problem"),
    [
        ({"temperature": 1}, "temperature"),
        ({"top_p": 0.5}, "top_p"),
        ({"top_k": 5}, "top_k"),
        ({"seed": 5}, "seed: Extra inputs are not permitted"),
        ({"tools": [TOOL], "tool_choice": {"type": "any"}}, "tool_choice"),
        ({"tools": [TOOL], "tool_choice": {"type": "tool", "name": "weather"}}, "tool_choice"),
        ({"thinking": {"type": "enabled", "budget_tokens": 5}}, "thinking.type.enabled"),
        ({"messages": [user(), assistant()]}, "prefill"),
        ({"messages": [assistant(), user()]}, "first message"),
        ({"messages": [user(), {"role": "tool", "content": "x"}]}, "messages.1.role"),
        ({"messages": [user(), {"role": "system", "content": "x"}, user()]}, "end the user's turn"),
        ({"messages": [user([{"type": "text", "text": ""}])]}, "must be non-empty"),
        ({"messages": [user(), assistant([USE]), user()]}, "do not match"),
        ({"messages": [user([RESULT])]}, "do not match"),
    ],
)
def test_what_current_models_refuse(
    client: httpx2.Client, fields: dict[str, JsonValue], problem: str
) -> None:
    response = client.post(ANTHROPIC, json={**chat(), **fields})
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert problem in response.json()["error"]["message"]


def test_a_message_needs_a_version(client: httpx2.Client) -> None:
    del client.headers["anthropic-version"]
    response = client.post(ANTHROPIC, json=chat())
    assert "anthropic-version" in response.json()["error"]["message"]


# Misbehaviour


@pytest.mark.parametrize(
    ("path", "status", "kind"),
    [
        (OPENAI, 401, "invalid_request_error"),
        (OPENAI, 429, "rate_limit_error"),
        (OPENAI, 503, "server_error"),
        (ANTHROPIC, 401, "authentication_error"),
        (ANTHROPIC, 429, "rate_limit_error"),
        (ANTHROPIC, 529, "overloaded_error"),
    ],
)
def test_a_failure_looks_like_the_provider(
    client: httpx2.Client, path: str, status: int, kind: str
) -> None:
    response = client.post(path, json=chat(f"fail={status},retry_after=1.5s"))
    assert response.status_code == status
    assert response.json()["error"]["type"] == kind
    assert response.headers["retry-after"] == "2"


def test_failures_with_a_probability_repeat_exactly(client: httpx2.Client) -> None:
    def statuses(client: httpx2.Client) -> list[int]:
        request = chat("fail=429@0.5")
        return [client.post(OPENAI, json=request).status_code for _ in range(20)]

    first = statuses(client)
    assert set(first) == {200, 429}
    with running(FakeProvider()) as url, httpx2.Client(base_url=url, trust_env=False) as other:
        assert statuses(other) == first


def test_a_header_replaces_the_script_in_the_model_name(client: httpx2.Client) -> None:
    response = client.post(OPENAI, json=chat("tokens=4"), headers={"x-fake-script": "fail=500"})
    assert response.status_code == 500


def test_a_mistake_in_the_script_is_an_error(client: httpx2.Client) -> None:
    response = client.post(OPENAI, json=chat("tokns=4"))
    assert response.status_code == 400
    assert "tokns" in response.json()["error"]["message"]


def test_latency(client: httpx2.Client) -> None:
    started = time.monotonic()
    client.post(OPENAI, json=chat("latency=100ms"))
    assert time.monotonic() - started >= 0.1


def test_time_to_first_token_and_between_tokens(client: httpx2.Client) -> None:
    started = time.monotonic()
    with client.stream("POST", OPENAI, json=chat("tokens=3,ttft=100ms,gap=50ms", stream=True)) as r:
        headers = time.monotonic() - started
        r.read()
    assert headers < 0.1
    assert time.monotonic() - started >= 0.2


@pytest.mark.parametrize("path", [OPENAI, ANTHROPIC])
def test_an_error_event_in_a_stream(client: httpx2.Client, path: str) -> None:
    response = client.post(path, json=chat("tokens=9,error_after=2", stream=True))
    assert response.status_code == 200
    assert "error" in json.loads(events(response.text)[-1][1])


def test_a_dropped_stream(client: httpx2.Client, provider: FakeProvider) -> None:
    with pytest.raises(httpx2.RemoteProtocolError):
        client.post(OPENAI, json=chat("drop_after=2", stream=True))
    eventually(lambda: provider.stats.failed == 1)


# Counters


def test_a_client_that_leaves_a_stalled_stream_is_counted(
    client: httpx2.Client, provider: FakeProvider
) -> None:
    with client.stream("POST", OPENAI, json=chat("stall_after=2", stream=True)) as response:
        # Without a name, the iterator would be gone after this line, and the connection with it.
        pieces = response.iter_bytes()
        next(pieces)
        assert (provider.stats.active, provider.stats.cancelled) == (1, 0)
    eventually(lambda: (provider.stats.active, provider.stats.cancelled) == (0, 1))
    assert provider.stats.completed == 0


def test_a_client_that_leaves_before_the_answer_is_counted(
    client: httpx2.Client, provider: FakeProvider
) -> None:
    with pytest.raises(httpx2.ReadTimeout):
        client.post(OPENAI, json=chat("latency=30s"), timeout=0.1)
    eventually(lambda: provider.stats.cancelled == 1)


def test_the_counters_can_be_read_over_http(client: httpx2.Client, provider: FakeProvider) -> None:
    client.post(OPENAI, json=chat())
    client.post(OPENAI, json=chat("fail=500"))
    # An answer can arrive before the provider has counted it.
    eventually(lambda: provider.stats.active == 0)
    assert client.get("/fake/stats").json() == {
        "requests": 2,
        "active": 0,
        "completed": 1,
        "failed": 1,
        "cancelled": 0,
        "models": {"fake/": 1, "fake/fail=500": 1},
    }


def test_the_last_request_is_kept_for_tests(client: httpx2.Client, provider: FakeProvider) -> None:
    client.post(OPENAI, json=chat(user="ada"), headers={"authorization": "Bearer abc"})
    assert provider.last_request is not None
    assert provider.last_request.headers["authorization"] == "Bearer abc"
    assert provider.last_request.body["user"] == "ada"
