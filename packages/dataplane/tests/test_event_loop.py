"""Nothing may hold up the event loop, because all requests in a process share it."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING

import httpx2
import pytest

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


CASES = {
    "a small request": (CHAT, conversation(1), answering(completion("hi"))),
    "a request just below the limit for threads": (
        CHAT,
        conversation(3_500),
        answering(completion("hi")),
    ),
    # 10,000 messages is the most that is promised. Hundreds of thousands of tiny ones would
    # fail, here and in the case after the next: see `offload`.
    "a very long conversation": (CHAT, conversation(10_000, 800), answering(completion("hi"))),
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
