"""The adapter for OpenAI."""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic_core import to_json

from tallygate.core.errors import ErrorClass, UpstreamError
from tallygate.core.openai.embeddings import EmbeddingRequest
from tallygate.providers.openai import OpenAIAdapter, OpenAIStreamReader
from tallygate.providers.openai_compatible import CompatibleStreamReader
from tallygate.providers.registry import adapter_type
from tallygate.providers.sse import DONE, ServerSentEvent, encode
from tallygate.testing.golden import canonical, golden_files
from tallygate.testing.upstream import (
    DEPLOYMENT,
    TIMEOUTS,
    CannedClient,
    Streamed,
    adapter,
    chat_request,
    streamed,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from pydantic import JsonValue

pytestmark = pytest.mark.anyio

FILES = golden_files("openai")
USAGE: JsonValue = {"prompt_tokens": 9, "completion_tokens": 2, "total_tokens": 11}
SHOW_USAGE: JsonValue = {"include_usage": True}


def chunk(delta: JsonValue = None, **fields: JsonValue) -> dict[str, JsonValue]:
    """A chunk with this delta, or without any choices."""
    choice: JsonValue = {"index": 0, "delta": delta, "finish_reason": None}
    return {
        "id": "c",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "m",
        "choices": [] if delta is None else [choice],
        **fields,
    }


def events(*chunks: JsonValue) -> bytes:
    return b"".join(encode(json.dumps(item).encode()) for item in chunks)


def compact(*chunks: JsonValue) -> bytes:
    """Without spaces, as OpenAI sends it."""
    return b"".join(encode(to_json(item)) for item in chunks)


def test_it_is_installed() -> None:
    assert adapter_type("openai") is OpenAIAdapter


async def test_the_request() -> None:
    client = CannedClient.json(FILES["chat-default-response"].body)
    tool: JsonValue = {"type": "function", "function": {"name": "f"}, "x_new": 1}
    asked = chat_request(temperature=0.5, tools=[tool], x_unknown={"a": None})
    openai = adapter(OpenAIAdapter, client, organization="org-1")
    await openai.chat(asked, DEPLOYMENT, size=0)
    sent = client.requests[0]
    assert (sent.method, sent.url) == ("POST", "https://host/v1/chat/completions")
    assert sent.headers == {
        "Authorization": "Bearer secret",
        "OpenAI-Organization": "org-1",
        "Content-Type": "application/json",
    }
    assert canonical(sent.body) == canonical(
        {
            "model": "upstream-model",
            "messages": [{"role": "user", "content": "hello"}],
            "temperature": 0.5,
            "tools": [tool],
            "x_unknown": {"a": None},
        }
    )


async def test_the_answer_is_passed_on_as_it_is() -> None:
    body = FILES["chat-default-response"].body
    answer = await adapter(OpenAIAdapter, CannedClient.json(body)).chat(
        chat_request(), DEPLOYMENT, size=0
    )
    assert canonical(answer.body) == canonical(body)
    assert answer.usage is not None


async def test_what_another_provider_added_is_not_sent() -> None:
    """In a conversation that started with a Claude model. OpenAI refuses unknown fields."""
    client = CannedClient.json(FILES["chat-default-response"].body)
    earlier: JsonValue = {
        "role": "assistant",
        "content": "hi",
        "anthropic_content": [{"type": "text", "text": "hi"}],
    }
    asked = chat_request({"role": "user", "content": "a"}, earlier, {"role": "user", "content": ""})
    await adapter(OpenAIAdapter, client).chat(asked, DEPLOYMENT, size=0)
    messages = client.last_body["messages"]
    assert isinstance(messages, list)
    assert messages[1] == {"role": "assistant", "content": "hi"}


async def test_usage_is_always_asked_for_and_only_shown_on_request() -> None:
    """The gateway has to know what every answer costs."""
    pieces = [
        events(chunk({"role": "assistant", "content": ""}, usage=None)),
        events(chunk({"content": "hi"}, usage=None)),
        events(chunk(usage=USAGE)),
    ]
    for options, shown in [({}, 2), ({"stream_options": SHOW_USAGE}, 3)]:
        client = CannedClient.events(*pieces, DONE)
        result = await streamed(
            adapter(OpenAIAdapter, client), chat_request(stream=True, **options)
        )
        assert client.last_body["stream_options"] == SHOW_USAGE
        assert len(result.chunks) == shown
        assert result.usage is not None
        assert result.usage.total_tokens == 11
        assert [part.has_content for part in result.parts] == [False, True, False]


async def test_other_stream_options_are_kept() -> None:
    client = CannedClient.events(DONE)
    options: JsonValue = {"include_usage": False, "include_obfuscation": False}
    await streamed(
        adapter(OpenAIAdapter, client), chat_request(stream=True, stream_options=options)
    )
    assert client.last_body["stream_options"] == {**SHOW_USAGE, "include_obfuscation": False}  # type: ignore[dict-item]


async def test_every_recorded_chunk_comes_out_as_it_went_in() -> None:
    chunks = [file.body for file in FILES.values() if file.model == "ChatCompletionChunk"]
    client = CannedClient.events(events(*chunks) + DONE)
    result = await streamed(
        adapter(OpenAIAdapter, client), chat_request(stream=True, stream_options=SHOW_USAGE)
    )
    assert [canonical(item) for item in result.chunks] == [canonical(item) for item in chunks]


async def test_a_stream_without_an_end_was_cut_short() -> None:
    result = Streamed()
    client = CannedClient.events(events(chunk({"content": "hi"})))
    with pytest.raises(UpstreamError, match="too early"):
        await streamed(adapter(OpenAIAdapter, client), chat_request(), result)
    assert len(result.chunks) == 1


async def test_what_came_before_an_error_is_delivered() -> None:
    """Even if both arrive in one piece."""
    result = Streamed()
    error: JsonValue = {"error": {"message": "secret detail", "code": "server_error"}}
    client = CannedClient.events(events(chunk({"content": "hi"}), error) + DONE)
    with pytest.raises(UpstreamError) as caught:
        await streamed(adapter(OpenAIAdapter, client), chat_request(), result)
    assert caught.value.error_class is ErrorClass.SERVER_ERROR
    assert caught.value.may_be_billed
    assert "secret" not in caught.value.message
    assert len(result.chunks) == 1


async def test_ordinary_chunks_are_not_read_after_the_first_words() -> None:
    """Reading them costs time. This one shows the difference, because it is not valid."""
    first = chunk({"content": "hi"})
    unread = chunk({"content": "!"}, created="yesterday")
    client = CannedClient.events(compact(first), compact(unread), DONE)
    result = await streamed(adapter(OpenAIAdapter, client), chat_request(stream=True))
    assert result.chunks == [first, unread]
    for pieces in ([unread], [first, {**unread, "usage": USAGE}], [first, {**unread, "error": 1}]):
        client = CannedClient.events(compact(*pieces), DONE)
        with pytest.raises(UpstreamError):
            await streamed(adapter(OpenAIAdapter, client), chat_request(stream=True))


def ordinary(text: str, reason: str | None, usage: JsonValue, twice: bool) -> JsonValue:
    choice: JsonValue = {"index": 0, "delta": {"content": text}, "finish_reason": reason}
    other: JsonValue = {"index": 1, "delta": {"content": text}, "finish_reason": None}
    return chunk({}, usage=usage, choices=[choice, other] if twice else [choice])


words = st.sampled_from(["a", '"usage":null', '"finish_reason":null', '"error"', "\\", '"', "}"])
some_chunks = st.builds(
    ordinary,
    st.lists(words).map("".join),
    st.sampled_from([None, None, None, "stop"]),
    st.sampled_from([None, None, USAGE]),
    st.booleans(),
)


def openai_reader(show_usage: bool) -> OpenAIStreamReader:
    return OpenAIStreamReader(show_usage=show_usage)


def compatible_reader(show_usage: bool) -> OpenAIStreamReader:
    def repair(chunk: dict[str, JsonValue]) -> None:
        raise AssertionError(f"nothing is wrong with {chunk}")

    return CompatibleStreamReader(repair, show_usage=show_usage)


@pytest.mark.parametrize("new_reader", [openai_reader, compatible_reader])
@given(chunks=st.lists(some_chunks, max_size=6), show_usage=st.booleans())
def test_not_reading_a_chunk_changes_nothing(
    new_reader: Callable[[bool], OpenAIStreamReader], chunks: list[JsonValue], show_usage: bool
) -> None:
    short = new_reader(show_usage)
    for item in chunks:
        event = ServerSentEvent(to_json(item))
        # A new reader has seen nothing yet, so it reads every chunk.
        full = new_reader(show_usage).read(event)
        part = short.read(event)
        assert part is not None
        assert full is not None
        assert (part.data, part.usage) == (full.data, full.usage)


@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (400, None, ErrorClass.BAD_REQUEST),
        (400, "context_length_exceeded", ErrorClass.CONTEXT_LENGTH),
        (400, "content_filter", ErrorClass.CONTENT_FILTERED),
        (401, "invalid_api_key", ErrorClass.AUTH_ERROR),
        (404, "model_not_found", ErrorClass.SERVER_ERROR),
        (429, "rate_limit_exceeded", ErrorClass.RATE_LIMITED),
        (500, None, ErrorClass.SERVER_ERROR),
        (503, None, ErrorClass.OVERLOADED),
        (302, None, ErrorClass.SERVER_ERROR),
    ],
)
async def test_errors(status: int, code: str | None, expected: ErrorClass) -> None:
    detail: JsonValue = {"message": "because", "type": "t", "param": "tools", "code": code}
    client = CannedClient.json({"error": detail}, status, **{"retry-after": "7"})
    with pytest.raises(UpstreamError) as caught:
        await adapter(OpenAIAdapter, client).chat(chat_request(), DEPLOYMENT, size=0)
    error = caught.value
    assert error.error_class is expected
    is_callers = 400 <= status < 404 and expected is not ErrorClass.AUTH_ERROR
    assert (error.message == "because") is is_callers
    assert error.param == ("tools" if is_callers else None)
    assert error.retry_after == (None if is_callers else timedelta(seconds=7))
    assert not error.may_be_billed


def test_nothing_secret_is_in_the_representation() -> None:
    openai = adapter(OpenAIAdapter, CannedClient())
    assert "secret" not in repr(vars(openai))


async def test_an_answer_that_makes_no_sense_is_not_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = CannedClient.json({"choices": "the secret answer"})
    with caplog.at_level(logging.DEBUG), pytest.raises(UpstreamError, match="cannot read"):
        await adapter(OpenAIAdapter, client).chat(chat_request(), DEPLOYMENT, size=0)
    assert "'created'" in caplog.text
    assert "secret" not in caplog.text


async def test_embeddings_are_passed_on_byte_for_byte() -> None:
    client = CannedClient(b'{"object" : "list"}')
    request = EmbeddingRequest.model_validate({"model": "alias", "input": "x"})
    answer = await adapter(OpenAIAdapter, client).embed(request, DEPLOYMENT, size=0)
    assert answer.body == b'{"object" : "list"}'
    assert client.last_body == {"model": "upstream-model", "input": "x"}


@pytest.mark.parametrize(
    ("answer", "tokens"),
    [
        (b'{"data":[{"embedding":[0.1]}],"usage":{"prompt_tokens":7,"total_tokens":7}}', 7),
        (b'{"usage": {"prompt_tokens": 7, "total_tokens": 7}, "data": [{}]}', 7),
        (b'{"usage":{"prompt_tokens":7,"total_tokens":7,"prompt_tokens_details":{"x":1}}}', 7),
        (b'{"data":[],"usage":null}', None),
        (b'{"data":[],"usage":{"prompt_tokens":"7"}}', None),
        (b'{"data":[],"usage":{"prompt_tok', None),
        (b'{"data":[{"embedding":[0.1]}]}', None),
        (b"", None),
    ],
)
async def test_the_usage_of_embeddings(answer: bytes, tokens: int | None) -> None:
    request = EmbeddingRequest.model_validate({"model": "alias", "input": "x"})
    openai = adapter(OpenAIAdapter, CannedClient(answer))
    usage = (await openai.embed(request, DEPLOYMENT, size=0)).usage
    assert (usage and usage.prompt_tokens) == tokens


@pytest.mark.parametrize("show_usage", [False, True])
async def test_the_service_tier_comes_with_the_usage(show_usage: bool) -> None:
    parts = compact(
        chunk({"content": "hi"}, service_tier="flex"),
        chunk(usage=USAGE, service_tier="flex"),
    )
    options: dict[str, JsonValue] = {"stream_options": SHOW_USAGE} if show_usage else {}
    client = CannedClient.events(parts + DONE)
    answer = await streamed(adapter(OpenAIAdapter, client), chat_request(**options))
    assert [part.service_tier for part in answer.parts if part.usage] == ["flex"]


async def test_the_models_of_an_account() -> None:
    model: JsonValue = {"id": "gpt", "object": "model", "created": 1, "owned_by": "openai"}
    client = CannedClient.json({"object": "list", "data": [model]})
    assert await adapter(OpenAIAdapter, client).list_models(TIMEOUTS) == ["gpt"]
    assert (client.requests[0].method, client.requests[0].body) == ("GET", b"")
