"""The data plane as an ASGI app."""

from __future__ import annotations

import gc
import re
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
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
from tallygate.core.money import Money, Unpriced
from tallygate.core.openai.base import to_json
from tallygate.core.openai.chat import ChatCompletionRequest
from tallygate.core.openai.embeddings import EmbeddingRequest
from tallygate.core.openai.models import Model, ModelList
from tallygate.dataplane.auth import check_route, may_use
from tallygate.dataplane.metering import (
    Attempted,
    Bill,
    Bound,
    with_output_limit,
)
from tallygate.dataplane.parsing import parse_request
from tallygate.dataplane.request_id import RequestIds
from tallygate.dataplane.streaming import ChatStream, until_disconnect
from tallygate.limits.estimate import estimate_chat, estimate_embedding, output_limit
from tallygate.limits.limiter import Limiter, Need
from tallygate.providers.offload import offload
from tallygate.providers.param_support import apply_support
from tallygate.routing.attempts import Attempts, Guards, Policy, Timing

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Mapping
    from contextlib import AbstractAsyncContextManager, AbstractContextManager

    from starlette.requests import Request
    from starlette.types import ASGIApp, Receive, Scope, Send

    from tallygate.config.snapshot import SnapshotKey
    from tallygate.core.clock import Clock
    from tallygate.dataplane.auth import Authenticator, Use
    from tallygate.dataplane.runtime import Current, Runtime, Target
    from tallygate.dataplane.runtime import Route as ModelRoute
    from tallygate.limits.estimate import Estimate
    from tallygate.limits.rules import Applying
    from tallygate.providers.adapter import Answer, ProviderAdapter, StreamPart
    from tallygate.providers.adapter import Deployment as UpstreamDeployment
    from tallygate.providers.http import Timeouts

DROPPED_PARAMS = "x-tallygate-dropped-params"
"""A response header with the parameters that the model does not take (ADR 0009)."""
TIMEOUT_MS = "x-tallygate-timeout-ms"
"""A request header that shortens the route's `totalMs` for this request (ADR 0023)."""
_MILLISECONDS = re.compile(r"[0-9]{1,20}")
_MAX_NAMES = 50


class Dataplane:
    """Serves the OpenAI API for the routes in the current runtime."""

    def __init__(  # noqa: PLR0913  # The parts of a gateway, each passed by name.
        self,
        current: Current,
        authenticator: Authenticator,
        *,
        max_request_bytes: int,
        limiter: Limiter | None = None,
        clock: Clock | None = None,
        lifespan: Callable[[], AbstractAsyncContextManager[None]] | None = None,
    ) -> None:
        clock = clock or SystemClock()
        self._timing = Timing(monotonic=clock.monotonic)
        self._current = current
        self._auth = authenticator
        self._max_request_bytes = max_request_bytes
        self._ids = IdGenerator(clock)
        self._limiter = limiter or Limiter(None, clock)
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
            route = runtime.route(asked.model)
            policy = _policy(route, request)
            calls = self._calls(runtime, route, asked)
            applying = runtime.rules.of(key, asked.model)
            bill = None
            if applying:
                estimate = await offload(lambda: estimate_chat(asked, body), size=len(body))
                if applying.bounds_output:
                    calls = [
                        replace(call, request=with_output_limit(call.request, call.target))
                        for call in calls
                    ]
                calls, bill = await self._bill(
                    applying,
                    calls,
                    # As it is sent: a target may not take the limit that the caller set.
                    lambda call: replace(estimate, output=output_limit(call.request)),
                    policy,
                )
                stack.push_async_callback(bill.end)
            attempts = self._attempts(route, policy, calls, bill)
            # Filled in for the target that answers, before anything is sent.
            headers: dict[str, str] = {}

            def deployment(
                call: _Call[ChatCompletionRequest], timeouts: Timeouts
            ) -> UpstreamDeployment:
                headers.clear()
                headers.update(call.headers)
                if bill is not None:
                    headers.update(bill.headers)
                return replace(call.target.deployment, timeouts=timeouts)

            if asked.stream:

                def attempt(
                    call: _Call[ChatCompletionRequest], timeouts: Timeouts
                ) -> AbstractAsyncContextManager[AsyncIterator[StreamPart]]:
                    upstream = deployment(call, timeouts)
                    parts = call.adapter.stream(call.request, upstream, size=len(body))
                    return parts if bill is None else _billed(bill, call, parts)

                @asynccontextmanager
                async def answering() -> AsyncIterator[AsyncIterator[StreamPart]]:
                    async with attempts.stream(attempt) as answer:
                        yield answer.parts

                # The stream keeps the runtime until it ends.
                return _Holding(ChatStream(answering(), headers), stack.pop_all())

            async def once(call: _Call[ChatCompletionRequest], timeouts: Timeouts) -> Answer:
                upstream = deployment(call, timeouts)
                with _attempt(bill, call) as attempted:
                    answer = await call.adapter.chat(call.request, upstream, size=len(body))
                    attempted.saw(answer)
                return answer

            async with until_disconnect(request.receive):
                answer = await attempts.call(once)
        response = _json(answer.body)
        response.headers.update(headers)
        return response

    def _calls(
        self, runtime: Runtime, route: ModelRoute, asked: ChatCompletionRequest
    ) -> list[_Call[ChatCompletionRequest]]:
        """The request for each target, with that target's parameter support (ADR 0009).

        A target that refuses one of the parameters is left out, as one without the capability
        is. A target the caller did not choose must not turn a failure that the caller can
        retry into a refusal.
        """
        calls: list[_Call[ChatCompletionRequest]] = []
        refusals: list[InvalidRequestError] = []
        for target in route.order("chat", self._timing.draw):
            try:
                sent, dropped = apply_support(asked, target.param_support)
            except InvalidRequestError as error:
                refusals.append(error)
                continue
            headers = {DROPPED_PARAMS: _names(dropped)} if dropped else {}
            calls.append(_Call(target, self._current.adapter(runtime, target), sent, headers))
        if not calls:
            raise refusals[0]
        return calls

    async def _bill[Asked](
        self,
        applying: Applying,
        calls: list[_Call[Asked]],
        estimate: Callable[[_Call[Asked]], Estimate],
        policy: Policy,
    ) -> tuple[list[_Call[Asked]], Bill]:
        """Admit a request that falls under limits (ADR 0010), and the calls it may make.

        A target whose prices cannot tell what the request might cost is left out while a
        budget that blocks applies.
        """
        bounded = [replace(call, bound=Bound.of(call.target, estimate(call))) for call in calls]
        reasons = [
            call.bound.cost.reason
            for call in bounded
            if call.bound is not None and isinstance(call.bound.cost, Unpriced)
        ]
        if reasons and applying.blocks_spending:
            bounded = [
                call
                for call in bounded
                if call.bound is not None and isinstance(call.bound.cost, Money)
            ]
            if not bounded:
                raise InvalidRequestError(
                    "A budget applies to this request, and what it might cost cannot be told: "
                    f"{reasons[0]}."
                )
        bounds = [call.bound for call in bounded if call.bound is not None]
        need = Need(
            input_tokens=max(bound.input_tokens for bound in bounds),
            output_tokens=max(bound.output_tokens for bound in bounds),
            cost=max(
                (bound.cost for bound in bounds if isinstance(bound.cost, Money)),
                default=Money(0),
            ),
        )
        grant = await self._limiter.admit(
            str(self._ids.new()), applying, need, longest=policy.timeouts.total
        )
        return bounded, Bill(grant)

    async def _embeddings(self, request: Request) -> Response:
        async with AsyncExitStack() as stack:
            runtime = await stack.enter_async_context(self._current.lease())
            key = self._caller(runtime, request, "embeddings")
            body = await self._body(request)
            asked = await offload(lambda: parse_request(EmbeddingRequest, body), size=len(body))
            check_route(key, asked.model)
            route = runtime.route(asked.model)
            policy = _policy(route, request)
            calls = [
                _Call(target, self._current.adapter(runtime, target), asked, {})
                for target in route.order("embeddings", self._timing.draw)
            ]
            applying = runtime.rules.of(key, asked.model)
            bill = None
            if applying:
                estimate = await offload(lambda: estimate_embedding(body), size=len(body))
                calls, bill = await self._bill(applying, calls, lambda _: estimate, policy)
                stack.push_async_callback(bill.end)
            attempts = self._attempts(route, policy, calls, bill)

            async def once(call: _Call[EmbeddingRequest], timeouts: Timeouts) -> Answer:
                deployment = replace(call.target.deployment, timeouts=timeouts)
                with _attempt(bill, call) as attempted:
                    answer = await call.adapter.embed(call.request, deployment, size=len(body))
                    attempted.saw(answer)
                return answer

            async with until_disconnect(request.receive):
                answer = await attempts.call(once)
        response = _json(answer.body)
        if bill is not None:
            response.headers.update(bill.headers)
        return response

    def _attempts[Asked](
        self, route: ModelRoute, policy: Policy, calls: list[_Call[Asked]], bill: Bill | None
    ) -> Attempts[_Call[Asked]]:
        health = self._current.health
        return Attempts(
            calls,
            policy,
            name=lambda call: call.target.name,
            timing=self._timing,
            guards=Guards(
                breaker=lambda call: health.breaker(call.target.id),
                budget=health.budget(route.id),
                afford=None if bill is None else bill.affords_another,
            ),
        )

    async def _models(self, request: Request) -> Response:
        async with self._current.lease() as runtime:
            key = self._caller(runtime, request, "models:read")
            created = int(runtime.loaded_at.timestamp())
            models = [
                Model(id=alias, object="model", created=created, owned_by="tallygate")
                for alias in sorted(runtime.routes)
                if may_use(key, alias)
            ]
        return _json(to_json(ModelList(object="list", data=models)))

    def _caller(self, runtime: Runtime, request: Request, use: Use) -> SnapshotKey:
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


@dataclass(frozen=True, slots=True)
class _Call[Asked]:
    """A request as one target gets it."""

    target: Target
    adapter: ProviderAdapter
    request: Asked
    headers: Mapping[str, str]
    bound: Bound | None = None
    """The most it can use there. Only for requests that fall under limits."""


def _attempt[Asked](bill: Bill | None, call: _Call[Asked]) -> AbstractContextManager[Attempted]:
    if bill is None or call.bound is None:
        return nullcontext(Attempted())
    return bill.attempt(call.bound)


@asynccontextmanager
async def _billed[Asked](
    bill: Bill,
    call: _Call[Asked],
    opening: AbstractAsyncContextManager[AsyncIterator[StreamPart]],
) -> AsyncIterator[AsyncIterator[StreamPart]]:
    with _attempt(bill, call) as attempted:
        async with opening as parts:
            yield attempted.watching(parts)


class _Holding:
    """An ASGI app that keeps what `held` holds until the app is done."""

    def __init__(self, app: ASGIApp, held: AsyncExitStack) -> None:
        self._app = app
        self._held = held

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async with self._held:
            await self._app(scope, receive, send)


def _policy(route: ModelRoute, request: Request) -> Policy:
    """The route's policy, with the total timeout the request asks for if that is shorter.

    A longer one is not an error: callers do not see the route's, and get the route's.
    """
    policy, asked = route.policy, request.headers.get(TIMEOUT_MS)
    if asked is None:
        return policy
    if not _MILLISECONDS.fullmatch(asked) or int(asked) == 0:
        raise InvalidRequestError(
            f"the {TIMEOUT_MS} header must be a whole number of milliseconds, 1 or more"
        )
    total = min(policy.timeouts.total, int(asked) / 1000)
    return replace(policy, timeouts=replace(policy.timeouts, total=total))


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
