"""Streams through the adapter for Anthropic."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from tallygate.core.errors import ErrorClass, UpstreamError
from tallygate.core.openai.chat import ChatCompletionChunk
from tallygate.providers.anthropic.adapter import AnthropicAdapter
from tallygate.providers.sse import encode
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
    from collections.abc import Iterable

    from pydantic import JsonValue

pytestmark = pytest.mark.anyio

type Json = dict[str, JsonValue]


def start(**usage: JsonValue) -> Json:
    counts: Json = {"input_tokens": 3, "output_tokens": 1, **usage}
    message: Json = {"id": "msg_1", "model": "claude-x", "content": [], "usage": counts}
    return {"type": "message_start", "message": message}


def block(index: int, content: Json, *deltas: Json) -> list[Json]:
    opened: Json = {"type": "content_block_start", "index": index, "content_block": content}
    pieces: list[Json] = [
        {"type": "content_block_delta", "index": index, "delta": delta} for delta in deltas
    ]
    return [opened, *pieces, {"type": "content_block_stop", "index": index}]


def text(index: int, *pieces: str) -> list[Json]:
    deltas: list[Json] = [{"type": "text_delta", "text": piece} for piece in pieces]
    return block(index, {"type": "text", "text": ""}, *deltas)


def tool(index: int, call_id: str, *pieces: str) -> list[Json]:
    deltas: list[Json] = [{"type": "input_json_delta", "partial_json": piece} for piece in pieces]
    use: Json = {"type": "tool_use", "id": call_id, "name": "weather", "input": {}}
    return block(index, use, *deltas)


def thinking(index: int, words: str, signature: str) -> list[Json]:
    return block(
        index,
        {"type": "thinking", "thinking": "", "signature": ""},
        {"type": "thinking_delta", "thinking": words},
        {"type": "signature_delta", "signature": signature},
    )


def end(stop_reason: str | None = "end_turn", **usage: JsonValue) -> list[Json]:
    counts: Json = {"output_tokens": 9, **usage}
    delta: Json = {"stop_reason": stop_reason, "stop_sequence": None}
    return [
        {"type": "message_delta", "delta": delta, "usage": counts},
        {"type": "message_stop"},
    ]


def wire(events: Iterable[Json]) -> bytes:
    return b"".join(encode(json.dumps(event).encode(), str(event.get("type"))) for event in events)


async def read(*events: Json, into: Streamed | None = None, show_usage: bool = False) -> Streamed:
    options: Json = {"stream_options": {"include_usage": True}} if show_usage else {}
    client = CannedClient.events(*(wire([event]) for event in events))
    result = await streamed(
        adapter(AnthropicAdapter, client), chat_request(stream=True, **options), into
    )
    for chunk in result.chunks:
        ChatCompletionChunk.model_validate_json(json.dumps(chunk))
    return result


def choices(result: Streamed) -> list[JsonValue]:
    found = []
    for chunk in result.chunks:
        assert isinstance(chunk, dict)
        assert isinstance(chunk["choices"], list)
        found += chunk["choices"]
    return found


def deltas(result: Streamed) -> list[JsonValue]:
    return [choice["delta"] for choice in choices(result) if isinstance(choice, dict)]


async def test_the_request_asks_for_a_stream() -> None:
    client = CannedClient.events(wire([start(), *end()]))
    show: JsonValue = {"include_usage": True}
    await streamed(
        adapter(AnthropicAdapter, client), chat_request(stream=True, stream_options=show)
    )
    assert client.last_body == {
        "model": "upstream-model",
        "max_tokens": DEPLOYMENT.max_output_tokens,
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
    }


async def test_text() -> None:
    ping: Json = {"type": "ping"}
    result = await read(start(), ping, *text(0, "Hel", "", "lo"), *text(1, "!"), *end())
    assert result.chunks[1] == {
        "id": "msg_1",
        "object": "chat.completion.chunk",
        "created": int(NOW.timestamp()),
        "model": "claude-x",
        "choices": [{"index": 0, "delta": {"content": "Hel"}, "finish_reason": None}],
    }
    assert deltas(result) == [
        {"role": "assistant", "content": ""},
        {"content": "Hel"},
        {"content": "lo"},
        {"content": "!"},
        {},
    ]
    assert [part.has_content for part in result.parts] == [False, True, True, True, True]
    client = CannedClient.events(wire([start(), ping, *text(0, "Hel"), *end()]))
    together = await streamed(adapter(AnthropicAdapter, client), chat_request(stream=True))
    assert len(together.parts) == 1
    assert len(together.chunks) == 3


async def test_tool_calls_are_counted_without_the_other_blocks() -> None:
    result = await read(
        start(),
        *text(0, "Let me look."),
        *tool(1, "toolu_1", "", '{"city": ', '"Bonn"}'),
        *tool(2, "toolu_2"),
        *end("tool_use"),
    )

    def begin(index: int, call_id: str) -> JsonValue:
        function: JsonValue = {"name": "weather", "arguments": ""}
        return {
            "tool_calls": [
                {"index": index, "id": call_id, "type": "function", "function": function}
            ]
        }

    def more(index: int, arguments: str) -> JsonValue:
        return {"tool_calls": [{"index": index, "function": {"arguments": arguments}}]}

    assert deltas(result)[2:] == [
        begin(0, "toolu_1"),
        more(0, '{"city": '),
        more(0, '"Bonn"}'),
        begin(1, "toolu_2"),
        more(1, "{}"),
        {},
    ]
    last = choices(result)[-1]
    assert isinstance(last, dict)
    assert last["finish_reason"] == "tool_calls"


async def test_thinking_comes_with_the_last_chunk() -> None:
    result = await read(
        start(),
        *thinking(0, "hmm", "sig"),
        *block(1, {"type": "redacted_thinking", "data": "xyz"}),
        *text(2, "Let me", " look."),
        *tool(3, "toolu_1", '{"city":', '"Bonn"}'),
        *end("tool_use"),
    )
    assert deltas(result)[-1] == {
        "anthropic_content": [
            {"type": "thinking", "thinking": "hmm", "signature": "sig"},
            {"type": "redacted_thinking", "data": "xyz"},
            {"type": "text", "text": "Let me look."},
            {"type": "tool_use", "id": "toolu_1", "name": "weather", "input": {"city": "Bonn"}},
        ]
    }
    assert "hmm" not in json.dumps(deltas(result)[:-1])


async def test_a_tool_call_that_was_cut_off_cannot_be_sent_back() -> None:
    result = await read(
        start(), *thinking(0, "", "sig"), *tool(1, "toolu_1", '{"city": "Bo'), *end("max_tokens")
    )
    assert deltas(result)[-1] == {}
    last = choices(result)[-1]
    assert isinstance(last, dict)
    assert last["finish_reason"] == "length"


async def test_usage() -> None:
    """Later reports replace earlier ones and may leave some out."""
    thought: JsonValue = {"thinking_tokens": 30}
    events = [
        start(cache_read_input_tokens=100, cache_creation_input_tokens=10),
        *text(0, "hi"),
        *end(input_tokens=None, output_tokens=40, output_tokens_details=thought),
    ]
    hidden = await read(*events)
    shown = await read(*events, show_usage=True)
    expected: JsonValue = {
        "prompt_tokens": 113,
        "completion_tokens": 40,
        "total_tokens": 153,
        "prompt_tokens_details": {"cached_tokens": 100, "cache_write_tokens": 10},
        "completion_tokens_details": {"reasoning_tokens": 30},
    }
    for result in (hidden, shown):
        assert result.usage is not None
        assert result.usage.model_dump(exclude_unset=True) == expected
    assert "prompt_tokens" not in json.dumps(hidden.chunks)
    last = shown.chunks[-1]
    assert isinstance(last, dict)
    assert (last["choices"], last["usage"]) == ([], expected)
    assert shown.chunks[:-1] == hidden.chunks


async def test_a_refusal_in_the_middle() -> None:
    events = [start(), *text(0, "Well"), *end("refusal")]
    delta = events[-2]["delta"]
    assert isinstance(delta, dict)
    delta["stop_details"] = {"type": "refusal", "explanation": "Not this."}
    result = await read(*events)
    assert deltas(result)[-1] == {"refusal": "Not this."}
    last = choices(result)[-1]
    assert isinstance(last, dict)
    assert last["finish_reason"] == "content_filter"


async def test_events_that_are_new_are_ignored() -> None:
    new: Json = {"type": "something_new", "index": "x"}
    delta: Json = {"type": "something_new"}
    odd = block(0, {"type": "something_new"}, delta)
    result = await read(start(), new, *odd, *text(1, "hi"), *end())
    assert len(deltas(result)) == 3


@pytest.mark.parametrize(
    ("kind", "expected"),
    [("overloaded_error", ErrorClass.OVERLOADED), ("api_error", ErrorClass.SERVER_ERROR)],
)
async def test_an_error_in_the_middle(kind: str, expected: ErrorClass) -> None:
    result = Streamed()
    problem: Json = {"type": "error", "error": {"type": kind, "message": "Overloaded"}}
    with pytest.raises(UpstreamError) as caught:
        await read(start(), *text(0, "hi"), problem, into=result)
    assert caught.value.error_class is expected
    assert len(deltas(result)) == 2


@pytest.mark.parametrize(
    "events",
    [
        [],
        [start(), *text(0, "hi")],
        [start(), *text(0, "hi"), end()[0]],
        [start(), *text(0, "hi"), end()[1]],
        [start(), *end(None)],
        [start(), *end("pause_turn")],
        text(0, "hi"),
        [start(), text(0, "hi")[1]],
        [{"type": "message_start"}],
        [{"no": "type"}],
    ],
)
async def test_a_stream_that_makes_no_sense(events: list[Json]) -> None:
    with pytest.raises(UpstreamError) as caught:
        await read(*events)
    assert caught.value.error_class is ErrorClass.SERVER_ERROR
