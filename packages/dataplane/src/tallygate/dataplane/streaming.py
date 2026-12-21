"""Sends a stream to the client, and notices when the client leaves."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from starlette.requests import ClientDisconnect

from tallygate.core.errors import GatewayError, error_reply
from tallygate.core.openai.base import to_json
from tallygate.providers.sse import DONE, encode

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator
    from contextlib import AbstractAsyncContextManager

    from starlette.types import Receive, Scope, Send

    from tallygate.core.openai.chat import ChatCompletionChunk

logger = logging.getLogger(__name__)

_MAX_HELD = 100
_HEADERS = [
    (b"content-type", b"text/event-stream; charset=utf-8"),
    (b"cache-control", b"no-cache"),
    # Tells nginx not to collect the stream before passing it on.
    (b"x-accel-buffering", b"no"),
]


@asynccontextmanager
async def until_disconnect(receive: Receive) -> AsyncGenerator[None]:
    """Cancel the block and raise `ClientDisconnect` once the client has left.

    The request body must have been read. Sending to a client that has left does nothing, so
    without this the gateway would go on paying for an answer that nobody gets.
    """
    # A timeout that starts when the client leaves. It cancels only this block, and only once,
    # so whatever the block does to clean up still runs.
    left = asyncio.timeout(None)

    async def watch() -> None:
        while (await receive())["type"] != "http.disconnect":
            pass
        left.reschedule(asyncio.get_running_loop().time())

    watcher = asyncio.create_task(watch())
    try:
        async with left:
            yield
    except TimeoutError:
        if left.expired():
            raise ClientDisconnect from None
        raise
    finally:
        watcher.cancel()


class ChatStream:
    """An ASGI response with the chunks of a chat completion.

    The status goes out with the first chunk that has any content. Until then a failure can
    still become a proper error response, which clients know how to retry.
    """

    def __init__(
        self,
        chunks: AbstractAsyncContextManager[AsyncIterator[ChatCompletionChunk]],
        *,
        farewell_seconds: float = 5.0,
    ) -> None:
        self._chunks = chunks
        self._farewell_seconds = farewell_seconds
        self._started = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            async with until_disconnect(receive), self._chunks as chunks:
                await self._send_all(chunks, send)
        except ClientDisconnect:
            return
        except GatewayError as error:
            if not self._started:
                raise
            logger.warning("a stream failed after it had started: %s", error.code)
            # The status is already sent, so this is the only way left to tell the client.
            event = encode(to_json(error_reply(error).body))
            try:
                async with asyncio.timeout(self._farewell_seconds):
                    await _write(send, event)
            except TimeoutError:
                # The client stopped reading. Returning now closes the connection.
                return
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _send_all(self, chunks: AsyncIterator[ChatCompletionChunk], send: Send) -> None:
        held: list[bytes] = []
        async for chunk in chunks:
            event = encode(to_json(chunk))
            if self._started:
                await _write(send, event)
                continue
            held.append(event)
            if _has_content(chunk) or len(held) == _MAX_HELD:
                await self._start(send)
                await _write(send, b"".join(held))
                held.clear()
        if not self._started:
            await self._start(send)
        await _write(send, b"".join(held) + DONE)

    async def _start(self, send: Send) -> None:
        self._started = True
        await send({"type": "http.response.start", "status": 200, "headers": _HEADERS})


async def _write(send: Send, data: bytes) -> None:
    await send({"type": "http.response.body", "body": data, "more_body": True})


def _has_content(chunk: ChatCompletionChunk) -> bool:
    """Providers often send the role at once, long before they know whether they can answer."""
    return any(
        choice.finish_reason or any(value for name, value in choice.delta if name != "role")
        for choice in chunk.choices
    )
