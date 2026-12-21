from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from tallygate.core.money import TokenCounts
from tallygate.core.openai.base import to_json
from tallygate.core.openai.chat import ChatCompletionChunk, ChunkChoice, Delta

if TYPE_CHECKING:
    from pydantic import JsonValue


def chunk(**fields: JsonValue) -> ChatCompletionChunk:
    body = {
        "id": "1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "m",
        "choices": [],
        **fields,
    }
    return ChatCompletionChunk.model_validate_json(json.dumps(body))


def test_the_last_chunk_carries_usage_and_no_choices() -> None:
    last = chunk(usage={"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5})
    assert last.choices == []
    assert last.usage is not None
    assert last.usage.token_counts() == TokenCounts(uncached_input=3, output=2)


def test_tool_call_deltas_may_hold_only_a_fragment_of_the_arguments() -> None:
    first: JsonValue = {"index": 1, "id": "c", "type": "function", "function": {"name": "f"}}
    later: JsonValue = {"index": 1, "function": {"arguments": '{"a'}}
    parsed = chunk(choices=[{"index": 0, "delta": {"tool_calls": [first, later]}}])
    calls = parsed.choices[0].delta.tool_calls
    assert calls is not None
    assert [call.index for call in calls] == [1, 1]
    assert [call.id for call in calls] == ["c", None]
    assert calls[1].function is not None
    assert calls[1].function.arguments == '{"a'


def test_an_empty_delta_stays_empty() -> None:
    built = ChatCompletionChunk(
        id="1",
        object="chat.completion.chunk",
        created=1,
        model="m",
        choices=[ChunkChoice(index=0, delta=Delta(), finish_reason="stop")],
    )
    assert json.loads(to_json(built))["choices"] == [
        {"index": 0, "delta": {}, "finish_reason": "stop"}
    ]


def test_a_whole_completion_is_not_a_chunk() -> None:
    with pytest.raises(ValidationError):
        chunk(object="chat.completion")
