"""Streams, and what happens when either side of one goes away."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import httpx2
import pytest

from tallygate.core.errors import ErrorClass, UpstreamError
from tallygate.core.openai.chat import ChatCompletionChunk
from tallygate.dataplane.streaming import ChatStream
from tallygate.providers.adapter import StreamPart
from tallygate.providers.sse import SSEDecoder
from tallygate.testing.golden import golden_files
from tallygate.testing.server import Slot, eventually

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator

    from pydantic import JsonValue
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from tallygate.testing.fake_provider.app import FakeProvider

CHAT = "/v1/chat/completions"

ROLE: JsonValue = {"role": "assistant", "content": ""}
HELLO: JsonValue = {"content": "hello"}


def chat(model: str = "chat", **more: JsonValue) -> dict[str, JsonValue]:
    messages: JsonValue = [{"role": "user", "content": "hello there"}]
    return {"model": model, "messages": messages, "stream": True, **more}


def chunk(delta: JsonValue, finish_reason: str | None = None) -> dict[str, JsonValue]:
    choice: JsonValue = {"index": 0, "delta": delta, "finish_reason": finish_reason}
    return {
        "id": "c",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "m",
        "choices": [choice],
    }


def events(raw: bytes) -> list[bytes]:
    return [event.data for event in SSEDecoder().feed(raw)]


def words(raw: bytes) -> str:
    chunks = [
        ChatCompletionChunk.model_validate_json(data)
        for data in events(raw)
        if data != b"[DONE]" and b'"error"' not in data
    ]
    return "".join(choice.delta.content or "" for chunk in chunks for choice in chunk.choices)


def provider_that_streams(*data: JsonValue, end: bytes = b"data: [DONE]\n\n") -> ASGIApp:
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        assert scope["type"] == "http"
        while (await receive()).get("more_body"):
            pass
        headers = [(b"content-type", b"text/event-stream")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        for item in data:
            body = b"data: " + json.dumps(item).encode() + b"\n\n"
            await send({"type": "http.response.body", "body": body, "more_body": True})
        await send({"type": "http.response.body", "body": end, "more_body": True})
        # Real servers do not always send the end of the response together with the last event.
        await asyncio.sleep(0.02)
        await send({"type": "http.response.body", "body": b""})

    return app


# A stream that works


def test_a_stream(client: httpx2.Client, provider: FakeProvider) -> None:
    response = client.post(CHAT, json=chat())
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/event-stream; charset=utf-8"
    assert response.headers["cache-control"] == "no-cache"
    assert words(response.content) == "the quick brown fox jumps"
    assert events(response.content)[-1] == b"[DONE]"
    eventually(lambda: provider.stats.completed == 1)
    assert provider.last_request is not None
    assert provider.last_request.body["stream"] is True


def test_usage_comes_through_when_it_was_asked_for(client: httpx2.Client) -> None:
    response = client.post(CHAT, json=chat(stream_options={"include_usage": True}))
    last = ChatCompletionChunk.model_validate_json(events(response.content)[-2])
    assert last.choices == []
    assert last.usage is not None
    assert last.usage.completion_tokens == 5


def test_chunks_arrive_as_they_are_made(client: httpx2.Client) -> None:
    """This stream takes 50 seconds. Its first words are here long before that."""
    with client.stream("POST", CHAT, json=chat("trickles")) as response:
        assert b"the" in next(piece for piece in response.iter_bytes() if b"the" in piece)


def test_chunks_from_the_api_reference_reach_the_caller_unchanged(
    client: httpx2.Client, upstream: tuple[Slot, str]
) -> None:
    files = [
        file for file in golden_files("openai").values() if file.model == "ChatCompletionChunk"
    ]
    assert files
    bodies = [file.body for file in files]
    upstream[0].app = provider_that_streams(*bodies)
    asked = chat(stream_options={"include_usage": True})
    received = events(client.post(CHAT, json=asked).content)
    assert [json.loads(data) for data in received[:-1]] == bodies


def test_connections_to_the_provider_are_used_again(
    client: httpx2.Client, upstream: tuple[Slot, str]
) -> None:
    ports: list[int] = []
    answer = provider_that_streams(chunk(HELLO))

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        ports.append(scope["client"][1])
        await answer(scope, receive, send)

    upstream[0].app = app
    for _ in range(3):
        client.post(CHAT, json=chat())
    assert len(set(ports)) == 1


# Failures before the first content are ordinary error responses


@pytest.mark.parametrize(
    ("model", "status", "code"),
    [
        ("status-429", 429, "upstream_rate_limited"),
        ("status-500", 502, "upstream_error"),
        ("status-400", 400, "upstream_bad_request"),
        ("slow-headers", 504, "upstream_timeout"),
        ("thinks-too-long", 504, "upstream_timeout"),
        ("stalls-0", 504, "upstream_timeout"),
        ("drops-0", 502, "upstream_error"),
        ("breaks-0", 502, "upstream_error"),
        ("nope", 404, "model_not_found"),
    ],
)
def test_a_failure_before_the_first_content(
    client: httpx2.Client, model: str, status: int, code: str
) -> None:
    response = client.post(CHAT, json=chat(model))
    assert response.status_code == status
    assert response.headers["content-type"] == "application/json"
    assert response.json()["error"]["code"] == code


@pytest.mark.parametrize(
    ("error", "status"),
    [
        ({"message": "m", "code": 429}, 429),
        ({"message": "m", "code": "context_length_exceeded"}, 400),
        ({"message": "m", "code": None}, 502),
    ],
)
def test_an_error_in_place_of_the_first_content(
    client: httpx2.Client, upstream: tuple[Slot, str], error: JsonValue, status: int
) -> None:
    upstream[0].app = provider_that_streams(chunk(ROLE), {"error": error})
    assert client.post(CHAT, json=chat()).status_code == status


def test_an_answer_that_is_not_a_stream(client: httpx2.Client, upstream: tuple[Slot, str]) -> None:
    upstream[0].app = provider_that_streams({"unknown": 1})
    assert client.post(CHAT, json=chat()).status_code == 502


@pytest.mark.parametrize(
    "first",
    [
        chunk(HELLO),
        chunk({"tool_calls": [{"index": 0, "id": "t"}]}),
        chunk({"reasoning_content": "hm"}),
        chunk({}, "stop"),
    ],
)
def test_what_counts_as_content(
    client: httpx2.Client, upstream: tuple[Slot, str], first: JsonValue
) -> None:
    """All of these are followed by a failure, which then comes too late for a status."""
    upstream[0].app = provider_that_streams(chunk(ROLE), first, {"error": {"message": "m"}})
    response = client.post(CHAT, json=chat())
    assert response.status_code == 200
    assert len(events(response.content)) == 3


def test_a_stream_without_any_content(client: httpx2.Client, upstream: tuple[Slot, str]) -> None:
    upstream[0].app = provider_that_streams(chunk(ROLE))
    response = client.post(CHAT, json=chat())
    assert response.status_code == 200
    assert events(response.content)[-1] == b"[DONE]"


def test_the_wait_for_content_does_not_use_up_memory(
    client: httpx2.Client, upstream: tuple[Slot, str]
) -> None:
    upstream[0].app = provider_that_streams(*[chunk(ROLE)] * 150, {"error": {"message": "m"}})
    response = client.post(CHAT, json=chat())
    assert response.status_code == 200
    assert len(events(response.content)) == 151


# Failures after that are events in the stream


@pytest.mark.parametrize(
    ("model", "code"),
    [
        ("stalls-2", "upstream_timeout"),
        ("drops-2", "upstream_error"),
        ("breaks-2", "upstream_error"),
        ("never-ends", "upstream_timeout"),
    ],
)
def test_a_failure_after_the_first_content(client: httpx2.Client, model: str, code: str) -> None:
    response = client.post(CHAT, json=chat(model))
    assert response.status_code == 200
    assert words(response.content).startswith("the quick")
    last = json.loads(events(response.content)[-1])
    assert last["error"]["code"] == code
    assert b"[DONE]" not in response.content


def test_a_stream_that_ends_without_saying_so_was_cut_short(
    client: httpx2.Client, upstream: tuple[Slot, str]
) -> None:
    upstream[0].app = provider_that_streams(chunk(HELLO), end=b"")
    assert b"ended too early" in events(client.post(CHAT, json=chat()).content)[-1]


# A client that leaves


@pytest.mark.parametrize(
    ("model", "stream"),
    [("waits", False), ("waits", True), ("thinks", True)],
)
def test_leaving_before_the_answer_cancels_the_request(
    gateway: str, provider: FakeProvider, model: str, stream: bool
) -> None:
    with (
        httpx2.Client(base_url=gateway, trust_env=False, timeout=0.3) as client,
        pytest.raises(httpx2.ReadTimeout),
    ):
        client.post(CHAT, json={**chat(model), "stream": stream})
    eventually(lambda: provider.stats.cancelled == 1)
    assert provider.stats.active == 0


def test_leaving_in_the_middle_cancels_the_request(
    client: httpx2.Client, provider: FakeProvider
) -> None:
    with client.stream("POST", CHAT, json=chat("trickles")) as response:
        # Without a name, the iterator would be gone after this line, and the connection with it.
        pieces = response.iter_bytes()
        for _ in range(3):
            next(pieces)
        assert (provider.stats.active, provider.stats.cancelled) == (1, 0)
    eventually(lambda: provider.stats.cancelled == 1)
    assert provider.stats.active == 0


@pytest.mark.anyio
async def test_a_client_that_stops_reading_is_not_waited_for_forever() -> None:
    sent: list[Message] = []

    @asynccontextmanager
    async def parts() -> AsyncGenerator[AsyncIterator[StreamPart]]:
        async def one_then_failure() -> AsyncGenerator[StreamPart]:
            yield StreamPart(data=b"data: {}\n\n", has_content=True)
            raise UpstreamError(ErrorClass.TIMEOUT, "no")

        yield one_then_failure()

    async def receive() -> Message:
        await asyncio.Event().wait()
        raise AssertionError

    async def send(message: Message) -> None:
        sent.append(message)
        if len(sent) == 3:
            await asyncio.Event().wait()

    async with asyncio.timeout(5):
        await ChatStream(parts(), farewell_seconds=0.01)({"type": "http"}, receive, send)
    assert len(sent) == 3
