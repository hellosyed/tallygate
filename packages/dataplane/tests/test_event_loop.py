"""Nothing may hold up the event loop, because all requests in a process share it."""

from __future__ import annotations

import gc
import json
import time
from bisect import bisect_left
from typing import TYPE_CHECKING

import httpx2
import pytest

from tallygate.core.errors import InvalidRequestError
from tallygate.core.openai.chat import MAX_MESSAGES
from tallygate.dataplane.crowding import MAX_ITEMS, MAX_PARTS, refuse_crowds

if TYPE_CHECKING:
    from collections.abc import Callable

    from pydantic import JsonValue
    from starlette.types import ASGIApp, Receive, Scope, Send

    from tallygate.testing.server import Slot

MIB = 1024 * 1024
ATTEMPTS = 3
"""The computer may be busy with something else. Code that is slow is slow every time."""

CHAT = "/v1/chat/completions"
EMBEDDINGS = "/v1/embeddings"

USER: dict[str, JsonValue] = {"role": "user", "content": "hello"}
CHUNK = {
    "id": "c",
    "object": "chat.completion.chunk",
    "created": 1,
    "model": "m",
    "choices": [{"index": 0, "delta": {"content": "word"}, "finish_reason": None}],
}


def completion(content: str) -> bytes:
    message = {"role": "assistant", "content": content}
    choice = {"index": 0, "message": message, "finish_reason": "stop"}
    answer = {"id": "c", "object": "chat.completion", "created": 1, "model": "m"}
    return json.dumps({**answer, "choices": [choice]}).encode()


def answering(body: bytes, content_type: str = "application/json") -> ASGIApp:
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        assert scope["type"] == "http"
        while (await receive()).get("more_body"):
            pass
        headers = [(b"content-type", content_type.encode())]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    return app


def slow_callbacks(
    caplog: pytest.LogCaptureFixture, client: httpx2.Client, act: Callable[[], object]
) -> list[str]:
    """What asyncio complained about, if it did so every time."""
    for _ in range(ATTEMPTS):
        caplog.clear()
        act()
        # The answer can arrive before the callback that sent it has ended. One more round makes
        # sure that it has.
        client.get("/v1/models")
        slow = [record.getMessage() for record in caplog.records if record.name == "asyncio"]
        if not slow:
            break
    return slow


def conversation(messages: int, characters: int = 30) -> bytes:
    message = {"role": "user", "content": "word " * (characters // 5)}
    return json.dumps({"model": "chat", "messages": [message] * messages}).encode()


TEXT: JsonValue = {"type": "text", "text": "a"}
CALL: JsonValue = {
    "id": "a",
    "type": "function",
    "function": {"name": "weather", "arguments": "{}"},
}
TURN: list[JsonValue] = [
    {"role": "assistant", "content": None, "tool_calls": [CALL]},
    {"role": "tool", "tool_call_id": "a", "content": "rain"},
]
PARAMETERS: JsonValue = {"type": "object", "properties": {"city": {"type": "string"}}}
TOOL: JsonValue = {
    "type": "function",
    "function": {"name": "a", "description": "b", "parameters": PARAMETERS},
}


def as_many_as_allowed(
    request: Callable[[int], list[JsonValue]], model: str = "chat", *, tools: bool = False
) -> bytes:
    """The largest request of this kind that has no more parts than the gateway accepts."""

    def body(count: int) -> bytes:
        made = request(count)
        fields = {"messages": [USER], "tools": made} if tools else {"messages": made}
        return json.dumps({"model": model, **fields}).encode()

    def is_refused(count: int) -> bool:
        try:
            refuse_crowds(body(count))
        except InvalidRequestError:
            return True
        return False

    # The first that is refused has this index in a range that starts at 1, so it is one more.
    return body(bisect_left(range(1, MAX_PARTS), True, key=is_refused))


def padded(message: bytes, times: int = 1) -> bytes:
    """A request with the same message over and over, written exactly as given."""
    return b'{"model": "chat", "messages": [' + b",".join([message] * times) + b"]}"


HI = answering(completion("hi"))
CLAUDE = json.dumps(
    {
        "id": "a",
        "type": "message",
        "role": "assistant",
        "model": "m",
        "content": [{"type": "text", "text": "hi"}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
).encode()

CASES = {
    "a small request": (CHAT, conversation(1), HI),
    "a request just below the limit for threads": (CHAT, conversation(900), HI),
    "a very long conversation": (CHAT, conversation(MAX_MESSAGES, 800), HI),
    "as many short messages as are allowed": (
        CHAT,
        padded(b'{"\\u0072ole": "user", "content": ""}', MAX_MESSAGES),
        HI,
    ),
    "as many content parts as are allowed": (
        CHAT,
        as_many_as_allowed(lambda count: [{**USER, "content": [TEXT] * count}]),
        HI,
    ),
    "as many messages with several parts as are allowed": (
        CHAT,
        as_many_as_allowed(lambda count: [{**USER, "content": [TEXT] * 2}] * count),
        HI,
    ),
    "as many tool calls as are allowed": (
        CHAT,
        as_many_as_allowed(
            lambda count: [
                USER,
                {"role": "assistant", "content": None, "tool_calls": [CALL] * count},
            ]
        ),
        HI,
    ),
    "as many turns with tools as are allowed": (
        CHAT,
        as_many_as_allowed(lambda count: [USER, *TURN * count]),
        HI,
    ),
    "as many turns with tools as are allowed, for Claude": (
        CHAT,
        as_many_as_allowed(lambda count: [USER, *TURN * count], "claude"),
        answering(CLAUDE),
    ),
    "as many tools as are allowed": (
        CHAT,
        as_many_as_allowed(lambda count: [TOOL] * count, tools=True),
        HI,
    ),
    "as many tokens as are allowed": (
        EMBEDDINGS,
        b'{"model": "embed", "input": [' + b"1000," * (MAX_ITEMS - 100) + b"1]}",
        answering(b"{}"),
    ),
    "as many texts to embed as are allowed": (
        EMBEDDINGS,
        b'{"model": "embed", "input": [' + b'"a",' * (MAX_ITEMS - 100) + b'"a"]}',
        answering(b"{}"),
    ),
    "far too many messages": (
        CHAT,
        padded(b'{"\\u0072ole": "user", "content": ""}', 500_000),
        HI,
    ),
    "far too many parts of a message": (
        CHAT,
        padded(b'{"role": "user", "content": [%s]}' % (b'{"type": "text", "text": ""},' * 500_000)),
        HI,
    ),
    "far too many tools": (
        CHAT,
        padded(b'{"role": "user", "content": ""}').replace(
            b"[", b"[" + b'{"type": "x"},' * 1_000_000, 1
        ),
        HI,
    ),
    "a field that nobody knows with far too many items": (
        CHAT,
        conversation(1)[:-1] + b', "x": [' + b"1," * 10_000_000 + b"1]}",
        HI,
    ),
    "a long text full of punctuation": (
        CHAT,
        # Far more than the limits, if it counted. Not longer, because decoding this many escaped
        # characters takes time as well: see ADR 0013.
        conversation(1, 5).replace(b"word", b'{\\"a\\": [1, 2]},' * (MIB // 8)),
        HI,
    ),
    "a request with a large image": (
        # Not larger, because the client and the provider in this test have to handle it as well,
        # in the same process as the gateway. That doubles the time.
        CHAT,
        json.dumps({"model": "chat", "messages": [{**USER, "content": "x" * 10 * MIB}]}).encode(),
        HI,
    ),
    "a request that is wrong everywhere": (
        CHAT,
        conversation(MAX_MESSAGES, 800).replace(b'"content"', b'"contents"'),
        HI,
    ),
    "a long answer": (CHAT, conversation(1), answering(completion("a line\n" * 600_000))),
    "an answer with a large image": (CHAT, conversation(1), answering(completion("x" * 16 * MIB))),
    "many vectors": (
        EMBEDDINGS,
        b'{"model": "embed", "input": "a"}',
        answering(b'{"data": [' + b"0.12345," * 3 * MIB + b"0]}"),
    ),
    "a long stream that arrives at once": (
        CHAT,
        json.dumps({"model": "chat", "messages": [USER], "stream": True}).encode(),
        answering(
            (b"data: " + json.dumps(CHUNK).encode() + b"\n\n") * 10_000 + b"data: [DONE]\n\n",
            "text/event-stream",
        ),
    ),
}


@pytest.mark.parametrize("case", CASES)
def test_no_callback_takes_longer_than_50_ms(
    case: str,
    upstream: tuple[Slot, str],
    watched_gateway: tuple[Slot, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    path, body, upstream[0].app = CASES[case]
    with httpx2.Client(base_url=watched_gateway[1], trust_env=False, timeout=30) as client:
        assert slow_callbacks(caplog, client, lambda: client.post(path, content=body)) == []
        # A request that is refused too early would be fast, and would show nothing.
        expected = 400 if "far too many" in case or "wrong" in case else 200
        assert client.post(path, content=body).status_code == expected


@pytest.mark.usefixtures("watched_gateway")
def test_the_garbage_collector_leaves_out_what_was_there_at_the_start() -> None:
    assert gc.get_freeze_count() > 0


def test_a_slow_callback_would_be_noticed(
    watched_gateway: tuple[Slot, str], caplog: pytest.LogCaptureFixture
) -> None:
    async def slow(scope: Scope, receive: Receive, send: Send) -> None:
        time.sleep(0.06)  # noqa: ASYNC251
        await answering(b"")(scope, receive, send)

    slot, url = watched_gateway
    dataplane, slot.app = slot.app, slow
    try:
        with httpx2.Client(base_url=url, trust_env=False) as client:
            assert slow_callbacks(caplog, client, lambda: client.get("/"))
    finally:
        slot.app = dataplane
