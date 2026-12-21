"""What must hold for every conversation with Claude, not only for the examples."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from hypothesis import given
from hypothesis import strategies as st

from tallygate.core.openai.chat import ChatCompletionRequest
from tallygate.providers.anthropic.messages import transcode_messages
from tallygate.providers.anthropic.response import decode_message
from tallygate.providers.anthropic.stream import AnthropicStreamReader
from tallygate.providers.sse import SSEDecoder, encode

if TYPE_CHECKING:
    from pydantic import JsonValue

type Json = dict[str, JsonValue]

MODEL = "claude-haiku-5-5"

words = st.text(st.characters(codec="utf-8"), min_size=1, max_size=8)
json_values: st.SearchStrategy[JsonValue] = (
    st.none() | st.booleans() | st.integers(-(2**53), 2**53) | words
)
json_objects: st.SearchStrategy[Json] = st.dictionaries(words, json_values, max_size=3)


@st.composite
def contents(draw: st.DrawFn) -> list[Json]:
    """What Claude can say in one message: thinking, texts and tool calls."""
    blocks: list[Json] = []
    for kind in draw(st.lists(st.sampled_from(["text", "thinking", "redacted"]), max_size=4)):
        if kind == "text":
            blocks.append({"type": "text", "text": draw(words)})
        elif kind == "thinking":
            thinking = draw(st.just("") | words)
            blocks.append({"type": "thinking", "thinking": thinking, "signature": draw(words)})
        else:
            blocks.append({"type": "redacted_thinking", "data": draw(words)})
    for index, arguments in enumerate(draw(st.lists(json_objects, max_size=2))):
        blocks.append({"type": "tool_use", "id": f"toolu_{index}", "name": "f", "input": arguments})
    return blocks


def message(content: list[Json]) -> Json:
    called = any(block["type"] == "tool_use" for block in content)
    return {
        "id": "msg_1",
        "model": MODEL,
        "content": list(content),
        "stop_reason": "tool_use" if called else "end_turn",
        "usage": {"input_tokens": 3, "output_tokens": 2},
    }


def answered(content: list[Json]) -> Json:
    """The message that the caller gets, and should return."""
    answer = decode_message(json.dumps(message(content)).encode(), 1)
    said: Json = json.loads(answer.body)["choices"][0]["message"]
    return said


def results(said: Json) -> list[JsonValue]:
    calls = said.get("tool_calls")
    return [
        {"role": "tool", "tool_call_id": call["id"], "content": "ok"}
        for call in (calls if isinstance(calls, list) else [])
        if isinstance(call, dict)
    ]


def transcoded(messages: list[JsonValue]) -> tuple[list[JsonValue], Json]:
    request = ChatCompletionRequest.model_validate({"model": "m", "messages": messages})
    return transcode_messages(request.messages, MODEL)


@given(content=contents())
def test_what_claude_said_goes_back_unchanged(content: list[Json]) -> None:
    said = answered(content)
    user: JsonValue = {"role": "user", "content": "hi"}
    messages, _ = transcoded([user, said, *results(said), user])
    if not content:
        assert len(messages) == 2
        return
    returned = messages[1]
    assert isinstance(returned, dict)
    if any(block["type"] in {"thinking", "redacted_thinking"} for block in content):
        assert returned["content"] == content
    else:
        # Texts next to each other become one, because OpenAI's format has only one.
        text = "".join(str(block["text"]) for block in content if block["type"] == "text")
        joined: list[JsonValue] = [{"type": "text", "text": text}] if text else []
        joined += [block for block in content if block["type"] == "tool_use"]
        assert returned["content"] == joined


turns = st.lists(
    st.tuples(
        st.lists(st.sampled_from(["user", "system", "developer"]), min_size=1, max_size=3),
        contents().filter(bool),
    ),
    min_size=1,
    max_size=4,
)


@given(turns=turns)
def test_a_longer_conversation_starts_with_the_shorter_one(
    turns: list[tuple[list[str], list[Json]]],
) -> None:
    """Otherwise Claude's thinking would no longer belong to what comes before it."""
    messages: list[JsonValue] = [{"role": "user", "content": "start"}]
    earlier: list[JsonValue] = []
    system: Json | None = None
    for roles, content in turns:
        messages += [{"role": role, "content": f"{role} says"} for role in roles]
        now, instructions = transcoded(messages)
        assert now[: len(earlier)] == earlier
        assert system is None or instructions == system
        earlier, system = now, instructions
        said = answered(content)
        messages += [said, *results(said)]


@given(content=contents(), cuts=st.lists(st.integers(1, 40), max_size=30), data=st.data())
def test_a_stream_says_the_same_as_a_whole_answer(
    content: list[Json], cuts: list[int], data: st.DataObject
) -> None:
    """Wherever the texts, the arguments and the bytes are cut."""

    def pieces(text: str) -> list[str]:
        size = data.draw(st.integers(1, 5))
        return [text[start : start + size] for start in range(0, len(text), size)]

    whole = message(content)
    events: list[Json] = [{"type": "message_start", "message": {**whole, "content": []}}]
    for index, block in enumerate(content):
        start, deltas = dict(block), list[Json]()
        if block["type"] == "text":
            start["text"] = ""
            deltas = [{"type": "text_delta", "text": item} for item in pieces(str(block["text"]))]
        elif block["type"] == "tool_use":
            start["input"] = {}
            arguments = json.dumps(block["input"]) if block["input"] else ""
            deltas = [
                {"type": "input_json_delta", "partial_json": item} for item in pieces(arguments)
            ]
        elif block["type"] == "thinking":
            start |= {"thinking": "", "signature": ""}
            deltas = [
                {"type": "thinking_delta", "thinking": item}
                for item in pieces(str(block["thinking"]))
            ]
            deltas.append({"type": "signature_delta", "signature": block["signature"]})
        events.append({"type": "content_block_start", "index": index, "content_block": start})
        events += [
            {"type": "content_block_delta", "index": index, "delta": delta} for delta in deltas
        ]
        events.append({"type": "content_block_stop", "index": index})
    ending: Json = {"stop_reason": whole["stop_reason"]}
    events += [{"type": "message_delta", "delta": ending}, {"type": "message_stop"}]

    raw = b"".join(encode(json.dumps(event).encode()) for event in events)
    reader, decoder = AnthropicStreamReader(1, show_usage=False), SSEDecoder()
    sent = b""
    for cut in [*cuts, len(raw)]:
        for event in decoder.feed(raw[:cut]):
            part = reader.read(event)
            sent += part.data if part else b""
        raw = raw[cut:]
    assert reader.is_done

    text, calls, echo = "", dict[int, str](), None
    for chunk in SSEDecoder().feed(sent):
        delta = json.loads(chunk.data)["choices"][0]["delta"]
        text += delta.get("content") or ""
        echo = delta.get("anthropic_content", echo)
        for call in delta.get("tool_calls", []):
            calls[call["index"]] = calls.get(call["index"], "") + call["function"]["arguments"]
    expected = answered(content)
    assert (text or None) == expected["content"]
    assert echo == expected.get("anthropic_content")
    assert [json.loads(arguments) for _, arguments in sorted(calls.items())] == [
        block["input"] for block in content if block["type"] == "tool_use"
    ]
