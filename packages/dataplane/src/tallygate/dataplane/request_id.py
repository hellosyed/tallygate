"""Gives every response an id, so that a caller and an operator can talk about the same request."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from tallygate.core.ids import IdGenerator


class RequestIds:
    """Wraps the whole app, so that even its 500 responses have an id.

    An id that the client sends is ignored. It could be used twice, by mistake or on purpose.
    """

    def __init__(self, app: ASGIApp, ids: IdGenerator) -> None:
        self._app = app
        self._ids = ids

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        request_id = str(self._ids.new()).encode()

        async def send_with_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [
                    *message["headers"],
                    (b"x-tallygate-request-id", request_id),
                    # The name that the OpenAI SDKs look for.
                    (b"x-request-id", request_id),
                ]
            await send(message)

        await self._app(scope, receive, send_with_id)
