"""The data plane as an ASGI app."""

from __future__ import annotations

import gc
import re
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.responses import Response
from starlette.routing import Route

from tallygate.core.clock import SystemClock
from tallygate.core.errors import (
    GatewayError,
    InvalidRequestError,
    MethodNotAllowedError,
    RequestTooLargeError,
    UnknownUrlError,
    error_reply,
)
from tallygate.core.ids import IdGenerator
from tallygate.core.openai.base import to_json
from tallygate.core.openai.chat import ChatCompletionRequest
from tallygate.core.openai.embeddings import EmbeddingRequest
from tallygate.core.openai.models import Model, ModelList
from tallygate.dataplane.auth import check_route, may_use
from tallygate.dataplane.parsing import parse_request
from tallygate.dataplane.request_id import RequestIds
from tallygate.dataplane.streaming import ChatStream, until_disconnect
from tallygate.providers.offload import offload
from tallygate.providers.param_support import apply_support

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from contextlib import AbstractAsyncContextManager

    from starlette.requests import Request
    from starlette.types import ASGIApp, Receive, Scope, Send

    from tallygate.config.documents import Capability
    from tallygate.config.snapshot import SnapshotKey
    from tallygate.core.clock import Clock
    from tallygate.dataplane.auth import Authenticator, Use
    from tallygate.dataplane.runtime import Current, Runtime, Target

DROPPED_PARAMS = "x-tallygate-dropped-params"
"""A response header with the parameters that the model does not take (ADR 0009)."""
_MAX_NAMES = 50


class Dataplane:
    """Serves the OpenAI API for the routes in the current runtime."""

    def __init__(
        self,
        current: Current,
        *,
        max_request_bytes: int,
        clock: Clock | None = None,
        lifespan: Callable[[], AbstractAsyncContextManager[None]] | None = None,
        authenticator: Authenticator | None = None,
    ) -> None:
        clock = clock or SystemClock()
        self._current = current
        self._auth = authenticator
        self._max_request_bytes = max_request_bytes
        self._ids = IdGenerator(clock)
        self._background = lifespan

    def app(self) -> ASGIApp:
        app = Starlette(
            routes=[
                Route("/v1/chat/completions", self._chat, methods=["POST"]),
                Route("/v1/embeddings", self._embeddings, methods=["POST"]),
                Route("/v1/models", self._models, methods=["GET"]),
                Route("/healthz", _healthy, methods=["GET"]),
                Route("/readyz", self._ready, methods=["GET"]),
            ],
            # `Exception` is for bugs. The server logs those as well.
            exception_handlers={
                GatewayError: _on_error,
                HTTPException: _on_http_error,
                ClientDisconnect: _on_disconnect,
                Exception: _on_error,
            },
            lifespan=self._lifespan,
        )
        app.router.redirect_slashes = False
        return RequestIds(app, self._ids)

    @asynccontextmanager
    async def _lifespan(self, _: Starlette) -> AsyncIterator[None]:
        # Python's garbage collector stops everything while it looks at all objects. Most of them
        # are modules and models from the start of the process, which never go away. From now on
        # it leaves those out.
        gc.collect()
        gc.freeze()
        async with AsyncExitStack() as stack:
            if self._background is not None:
                await stack.enter_async_context(self._background())
            try:
                yield
            finally:
                await self._current.aclose()

    async def _ready(self, _: Request) -> Response:
        # Ready with a config, from the control plane or from disk, whether or not the control
        # plane is up now.
        if self._current.runtime is None:
            return _json(b'{"status":"waiting for a configuration"}', 503)
        return _json(b'{"status":"ok"}')

    async def _chat(self, request: Request) -> ASGIApp:
        async with AsyncExitStack() as stack:
            runtime = await stack.enter_async_context(self._current.lease())
            key = self._caller(runtime, request, "chat")
            body = await self._body(request)
            asked = await offload(
                lambda: parse_request(ChatCompletionRequest, body), size=len(body)
            )
            check_route(key, asked.model)
            target = _with(runtime.target(asked.model), "chat", asked.model)
            asked, dropped = apply_support(asked, target.param_support)
            headers = {DROPPED_PARAMS: _names(dropped)} if dropped else {}
            adapter = self._current.adapter(runtime, target)
            if asked.stream:
                # The stream keeps the runtime until it ends.
                stream = ChatStream(
                    adapter.stream(asked, target.deployment, size=len(body)), headers
                )
                return _Holding(stream, stack.pop_all())
            async with until_disconnect(request.receive):
                answer = await adapter.chat(asked, target.deployment, size=len(body))
        response = _json(answer.body)
        response.headers.update(headers)
        return response

    async def _embeddings(self, request: Request) -> Response:
        async with self._current.lease() as runtime:
            key = self._caller(runtime, request, "embeddings")
            body = await self._body(request)
            asked = await offload(lambda: parse_request(EmbeddingRequest, body), size=len(body))
            check_route(key, asked.model)
            target = _with(runtime.target(asked.model), "embeddings", asked.model)
            adapter = self._current.adapter(runtime, target)
            async with until_disconnect(request.receive):
                answer = await adapter.embed(asked, target.deployment, size=len(body))
        return _json(answer.body)

    async def _models(self, request: Request) -> Response:
        async with self._current.lease() as runtime:
            key = self._caller(runtime, request, "models:read")
            created = int(runtime.loaded_at.timestamp())
            models = [
                Model(id=alias, object="model", created=created, owned_by="tallygate")
                for alias in sorted(runtime.targets)
                if may_use(key, alias)
            ]
        return _json(to_json(ModelList(object="list", data=models)))

    def _caller(self, runtime: Runtime, request: Request, use: Use) -> SnapshotKey | None:
        if self._auth is None:
            if runtime.authenticated:
                raise GatewayError("The gateway cannot check keys.")
            return None
        return self._auth.check(runtime, request, use)

    async def _body(self, request: Request) -> bytes:
        limit = self._max_request_bytes
        too_large = RequestTooLargeError(f"The request body is larger than {limit} bytes.")
        declared = request.headers.get("content-length", "")
        if declared.isdecimal() and int(declared) > limit:
            raise too_large
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise too_large
            chunks.append(chunk)
        return b"".join(chunks)


def _with(target: Target, capability: Capability, alias: str) -> Target:
    if capability not in target.capabilities:
        raise InvalidRequestError(f"The model '{alias}' does not support this.", param="model")
    return target


class _Holding:
    """An ASGI app that keeps what `held` holds until the app is done."""

    def __init__(self, app: ASGIApp, held: AsyncExitStack) -> None:
        self._app = app
        self._held = held

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async with self._held:
            await self._app(scope, receive, send)


def _names(dropped: list[str]) -> str:
    """For a header. The caller chose these names, so there can be many, or strange ones."""
    shown = [name for name in dropped if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)][:_MAX_NAMES]
    return ", ".join(shown if len(shown) == len(dropped) else [*shown, "..."])


async def _healthy(_: Request) -> Response:
    return _json(b'{"status":"ok"}')


def _json(body: bytes, status: int = 200) -> Response:
    return Response(body, status, media_type="application/json")


async def _on_error(_: Request, error: Exception) -> Response:
    reply = error_reply(error)
    response = _json(to_json(reply.body), reply.status)
    response.headers.update(reply.headers)
    return response


async def _on_disconnect(_: Request, __: Exception) -> Response:
    """The client left before it had an answer. Nobody will read this one."""
    return Response(status_code=400)


async def _on_http_error(request: Request, error: Exception) -> Response:
    """Starlette raises these itself, for an unknown path or method."""
    where = f"{request.method} {request.url.path}"
    if isinstance(error, HTTPException) and error.status_code == 405:  # noqa: PLR2004
        response = await _on_error(request, MethodNotAllowedError(f"{where} is not allowed."))
        response.headers.update(error.headers or {})
        return response
    return await _on_error(request, UnknownUrlError(f"There is nothing at {where}."))
