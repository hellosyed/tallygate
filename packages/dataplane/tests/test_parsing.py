"""Mistakes in a request are explained without repeating the request."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tallygate.core.errors import InvalidRequestError
from tallygate.core.openai.chat import MAX_MESSAGES, ChatCompletionRequest
from tallygate.core.openai.embeddings import EmbeddingRequest
from tallygate.dataplane.parsing import parse_request
from tallygate.testing.golden import golden_files

if TYPE_CHECKING:
    from pydantic import JsonValue

USER: JsonValue = {"role": "user", "content": "hello"}
NAMELESS_TOOL: JsonValue = {"type": "function", "function": {"description": "d"}}
PROMPT = "correct horse battery staple"


def problem(
    body: object, model: type[ChatCompletionRequest | EmbeddingRequest]
) -> InvalidRequestError:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    with pytest.raises(InvalidRequestError) as caught:
        parse_request(model, raw)
    return caught.value


def test_a_good_request_is_parsed() -> None:
    body = json.dumps({"model": "m", "messages": [USER]}).encode()
    assert parse_request(ChatCompletionRequest, body).model == "m"


@pytest.mark.parametrize(
    ("body", "param", "message"),
    [
        (b"{", None, "The request body is not valid JSON."),
        (b"", None, "The request body is not valid JSON."),
        (b'"\xff"', None, "The request body is not valid JSON."),
        ([], None, "The request body must be a JSON object."),
        ({"messages": [USER]}, "model", "Missing required parameter: 'model'."),
        ({"model": 5, "messages": [USER]}, "model", "expected a string."),
        ({"model": "m", "messages": []}, "messages", "at least 1 item"),
        ({"model": "m", "messages": USER}, "messages", "expected a list."),
        ({"model": "m", "messages": [5]}, "messages[0]", "expected an object."),
        (
            {"model": "m", "messages": [USER, {"content": "x"}]},
            "messages[1].role",
            "Missing required parameter: 'messages[1].role'.",
        ),
        (
            {"model": "m", "messages": [{"role": "wizard", "content": "x"}]},
            "messages[0].role",
            "expected one of 'system', 'developer', 'user'",
        ),
        (
            {"model": "m", "messages": [{"role": "user"}]},
            "messages[0].content",
            "Missing required parameter",
        ),
        (
            {"model": "m", "messages": [{"role": "user", "content": 5}]},
            "messages[0].content",
            "expected a string or a list.",
        ),
        (
            {
                "model": "m",
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "text"}]}
                ],
            },
            "messages[0].content[1].text",
            "Missing required parameter",
        ),
        (
            {
                "model": "m",
                "messages": [{"role": "user", "content": [{"type": "text", "text": 5}]}],
            },
            "messages[0].content[0].text",
            "expected a string.",
        ),
        (
            {
                "model": "m",
                "messages": [USER],
                "tools": [NAMELESS_TOOL],
            },
            "tools[0].function.name",
            "Missing required parameter",
        ),
        (
            {"model": "m", "messages": [USER], "temperature": "hot"},
            "temperature",
            "expected an integer or a number.",
        ),
        ({"model": "m", "messages": [USER], "stream": 1}, "stream", "expected true or false."),
        ({"model": "m", "messages": [USER], "n": 0}, "n", "greater than or equal to 1."),
        ({"model": "m", "messages": [USER], "stop": [5]}, "stop[0]", "expected a string."),
        (
            {"model": "m", "messages": [USER] * (MAX_MESSAGES + 1)},
            "messages",
            f"expected at most {MAX_MESSAGES} items.",
        ),
        ({"model": "m", "messages": [USER], "x": [{}] * 100_000}, None, "too many parts."),
    ],
)
def test_chat_mistakes(body: object, param: str | None, message: str) -> None:
    found = problem(body, ChatCompletionRequest)
    assert found.param == param
    assert message in found.message


@pytest.mark.parametrize(
    ("given_input", "param"),
    [(5, "input"), (["a", 5], "input[1]"), ([[1, "a"]], "input[0][1]"), (None, "input")],
)
def test_embedding_mistakes(given_input: JsonValue, param: str) -> None:
    assert problem({"model": "m", "input": given_input}, EmbeddingRequest).param == param


requests = [
    file.body for file in golden_files("openai").values() if file.model == "ChatCompletionRequest"
]


def with_prompts(value: JsonValue) -> JsonValue:
    """The same request with every free text replaced."""
    if isinstance(value, dict):
        # Kept, because without them every request would be wrong in the same way.
        return {
            key: item if key in {"role", "type"} else with_prompts(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [with_prompts(item) for item in value]
    return PROMPT if isinstance(value, str) else value


def damaged(value: JsonValue, draw: st.DrawFn) -> JsonValue:
    """Replace one part of a request, somewhere inside it, with something else."""
    options: list[JsonValue] = [None, 5, -1, True, PROMPT, [PROMPT], {PROMPT: PROMPT}, [], {}]
    if isinstance(value, dict) and value and draw(st.integers(0, 3)):
        key = draw(st.sampled_from(sorted(value)))
        return {**value, key: damaged(value[key], draw)}
    if isinstance(value, list) and value and draw(st.integers(0, 3)):
        index = draw(st.integers(0, len(value) - 1))
        return [*value[:index], damaged(value[index], draw), *value[index + 1 :]]
    return draw(st.sampled_from(options))


@given(data=st.data())
def test_no_mistake_repeats_what_the_caller_wrote(data: st.DataObject) -> None:
    @st.composite
    def bodies(draw: st.DrawFn) -> JsonValue:
        return damaged(with_prompts(draw(st.sampled_from(requests))), draw)

    error = mistake(json.dumps(data.draw(bodies())).encode())
    if error is not None:
        assert PROMPT not in f"{error.message} {error.param}"
        # A chained exception would put the request in a log.
        assert (error.__cause__, error.__context__) == (None, None)


def mistake(raw: bytes) -> InvalidRequestError | None:
    try:
        parse_request(ChatCompletionRequest, raw)
    except InvalidRequestError as error:
        return error
    return None


def test_many_mistakes_do_not_take_more_memory_than_one() -> None:
    """The parser stops at the first bad message."""
    body: JsonValue = {"model": "m", "messages": [{"role": "user", "content": 5}] * 1000}
    assert problem(body, ChatCompletionRequest).param == "messages[0].content"
