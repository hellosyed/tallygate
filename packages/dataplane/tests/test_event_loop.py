"""Nothing may hold up the event loop, because all requests in a process share it."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING

import httpx2
import pytest

from tallygate.dataplane.crowding import MAX_ITEMS, MAX_PARTS

if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.types import ASGIApp, Receive, Scope, Send

    from tallygate.testing.server import Slot

MIB = 1024 * 1024
ATTEMPTS = 3
"""The computer may be busy with something else. Code that is slow is slow every time."""

CHAT = "/v1/chat/completions"
EMBEDDINGS = "/v1/embeddings"

USER = {"role": "user", "content": "hello"}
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


def padded(message: bytes, times: int = 1) -> bytes:
    """A request with the same message over and over, written exactly as given."""
    return b'{"model": "chat", "messages": [' + b",".join([message] * times) + b"]}"


CASES = {
    "a small request": (CHAT, conversation(1), answering(completion("hi"))),
    "a request just below the limit for threads": (
        CHAT,
        conversation(3_500),
        answering(completion("hi")),
    ),
    "a very long conversation": (CHAT, conversation(10_000, 800), answering(completion("hi"))),
    "as many parts as are allowed": (
        CHAT,
        # A message has two fields.
        padded(b'{"\\u0072ole": "user", "content": ""}', (MAX_PARTS - 10) // 3),
        answering(completion("hi")),
    ),
    "as many items as are allowed": (
        EMBEDDINGS,
        b'{"model": "embed", "input": [' + b"1," * (MAX_ITEMS - 1) + b"1]}",
        answering(b"{}"),
    ),
    "far too many messages": (
        CHAT,
        padded(b'{"\\u0072ole": "user", "content": ""}', 500_000),
        answering(completion("hi")),
    ),
    "far too many parts of a message": (
        CHAT,
        padded(b'{"role": "user", "content": [%s]}' % (b'{"type": "text", "text": ""},' * 500_000)),
        answering(completion("hi")),
    ),
    "far too many tools": (
        CHAT,
        padded(b'{"role": "user", "content": ""}').replace(
            b"[", b"[" + b'{"type": "x"},' * 1_000_000, 1
        ),
        answering(completion("hi")),
    ),
    "a field that nobody knows with far too many items": (
        CHAT,
        conversation(1)[:-1] + b', "x": [' + b"1," * 10_000_000 + b"1]}",
        answering(completion("hi")),
    ),
    "a long text full of punctuation": (
        CHAT,
        conversation(1).replace(b"word", b'{\\"a\\": [1, 2]},' * MIB),
        answering(completion("hi")),
    ),
    "a request with a large image": (
        CHAT,
        json.dumps({"model": "chat", "messages": [{**USER, "content": "x" * 20 * MIB}]}).encode(),
        answering(completion("hi")),
    ),
    "a request that is wrong everywhere": (
        CHAT,
        conversation(10_000, 800).replace(b'"content"', b'"contents"'),
        answering(completion("hi")),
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
