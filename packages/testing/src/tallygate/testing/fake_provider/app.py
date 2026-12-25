"""The fake provider's server."""

from __future__ import annotations

import asyncio
import json
import math
import random
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from itertools import cycle, islice
from typing import TYPE_CHECKING

from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response

from tallygate.testing.fake_provider import anthropic, openai
from tallygate.testing.fake_provider.rules import check
from tallygate.testing.fake_provider.script import Script, ScriptError, parse_script
from tallygate.testing.fake_provider.wire import (
    Answer,
    BadRequestError,
    Body,
    Wire,
    count_words,
    dumps,
    messages,
    text,
)

if TYPE_CHECKING:
    from pydantic import JsonValue
    from starlette.types import Receive, Scope, Send

_WORDS = ("the", "quick", "brown", "fox", "jumps", "over", "the", "lazy", "dog")
_CHAT = "/v1/chat/completions"
_MESSAGES = "/v1/messages"
_EMBEDDINGS = "/v1/embeddings"


@dataclass(slots=True)
class Stats:
    """What happened to every model request so far."""

    requests: int = 0
    active: int = 0
    completed: int = 0
    failed: int = 0
    """Answered with an error, or broken on purpose."""
    cancelled: int = 0
    """The client left before the end."""
    models: dict[str, int] = field(default_factory=dict)
    """Requests by the model they asked for, to see which deployments a gateway tried."""


@dataclass(frozen=True, slots=True)
class Received:
    path: str
    headers: dict[str, str] = field(repr=False)
    body: Body = field(repr=False)


class FakeProvider:
    """An ASGI app that speaks the OpenAI and Anthropic formats.

    A request is scripted through its model name, `fake/tokens=5,fail=429@0.1`, or through an
    `x-fake-script` header, which wins. See `Script` for the instructions.
    """

    def __init__(self) -> None:
        self.stats = Stats()
        self.last_request: Received | None = None
        # A fixed seed, so that a failure rate gives the same failures in every run.
        self._random = random.Random(0)  # noqa: S311

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        request = Request(scope, receive)
        path = request.url.path
        if request.method == "GET" and path == "/fake/stats":
            await _json(asdict(self.stats))(scope, receive, send)
        elif request.method == "GET" and path == "/v1/models":
            await _json(openai.models())(scope, receive, send)
        elif request.method == "POST" and path in {_CHAT, _MESSAGES, _EMBEDDINGS}:
            await self._until_disconnect(request, send)
        else:
            await _json(openai.error(404, "Not found."), 404)(scope, receive, send)

    async def _until_disconnect(self, request: Request, send: Send) -> None:
        self.stats.requests += 1
        self.stats.active += 1
        try:
            body = await request.body()
        except ClientDisconnect:
            self.stats.active -= 1
            self.stats.cancelled += 1
            return
        # Sending to a client that has left does nothing, so the connection must be watched.
        answering = asyncio.create_task(self._answer(request, body, send))
        leaving = asyncio.create_task(_disconnected(request))
        try:
            await asyncio.wait({answering, leaving}, return_when=asyncio.FIRST_COMPLETED)
            if not answering.done():
                self.stats.cancelled += 1
            elif answering.result():
                self.stats.completed += 1
            else:
                self.stats.failed += 1
        finally:
            self.stats.active -= 1
            answering.cancel()
            leaving.cancel()

    async def _answer(self, request: Request, raw: bytes, send: Send) -> bool:
        """Do what the script says. False if that was a failure."""
        path = request.url.path
        error = anthropic.error if path == _MESSAGES else openai.error

        async def respond(response: Response) -> None:
            await response(request.scope, request.receive, send)

        try:
            body = _object(raw)
            self.last_request = Received(path, dict(request.headers), body)
            model = text(body, "model")
            self.stats.models[model] = self.stats.models.get(model, 0) + 1
            script = _script(request, body)
            await _pause(script.latency)
            if script.fail and self._random.random() < script.fail.probability:
                failure = _json(
                    error(script.fail.status, "The fake provider was told to fail."),
                    script.fail.status,
                )
                if script.retry_after is not None:
                    failure.headers["retry-after"] = str(
                        math.ceil(script.retry_after / timedelta(seconds=1))
                    )
                await respond(failure)
                return False
            if path == _EMBEDDINGS:
                await respond(_json(openai.embeddings(body)))
                return True
            if path == _MESSAGES:
                check(body, request.headers)
            wire, answer = _prepare(path, body, script)
        except (BadRequestError, ScriptError) as problem:
            await respond(_json(error(400, str(problem)), 400))
            return False
        if body.get("stream") is True:
            return await _stream(script, wire, answer, send)
        if script.stall_after is not None:
            await asyncio.Event().wait()
        await respond(_json(wire.whole()))
        return True


def _object(raw: bytes) -> Body:
    try:
        body = json.loads(raw)
    except ValueError as error:
        raise BadRequestError("The body is not valid JSON.") from error
    if not isinstance(body, dict):
        raise BadRequestError("The body must be an object.")
    return body


def _script(request: Request, body: Body) -> Script:
    model = text(body, "model")
    in_model = model.removeprefix("fake/") if model.startswith("fake/") else ""
    return parse_script(request.headers.get("x-fake-script", in_model))


def _prepare(path: str, body: Body, script: Script) -> tuple[Wire, Answer]:
    limit = anthropic.output_limit(body) if path == _MESSAGES else openai.output_limit(body)
    count = script.tokens if limit is None else min(script.tokens, limit)
    words = [
        word if index == 0 else f" {word}"
        for index, word in enumerate(islice(cycle(_WORDS), count))
    ]
    calls = anthropic.calls if path == _MESSAGES else openai.calls
    answer = Answer(
        words,
        count_words(messages(body)),
        cut_short=count < script.tokens,
        calls=calls(body, script.tools),
        thinking=script.thinking if path == _MESSAGES else 0,
    )
    format_ = anthropic.Messages if path == _MESSAGES else openai.ChatCompletions
    return format_(body, answer), answer


async def _stream(script: Script, wire: Wire, answer: Answer, send: Send) -> bool:
    async def write(data: bytes, *, more: bool = True) -> None:
        await send({"type": "http.response.body", "body": data, "more_body": more})

    headers = [(b"content-type", b"text/event-stream; charset=utf-8")]
    await send({"type": "http.response.start", "status": 200, "headers": headers})
    await write(wire.opening())
    await _pause(script.ttft)
    for index in range(len(answer.words) + 1):
        if index == script.stall_after:
            await asyncio.Event().wait()
        if index == script.drop_after:
            # Returning in the middle of a response makes the server close the connection.
            return False
        if index == script.error_after:
            await write(wire.failure(), more=False)
            return False
        if index < len(answer.words):
            await _pause(script.gap if index else timedelta(0))
            await write(wire.token(answer.words[index]))
    await write(wire.closing(), more=False)
    return True


async def _pause(time: timedelta) -> None:
    if time:
        await asyncio.sleep(time.total_seconds())


async def _disconnected(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        pass


def _json(value: JsonValue, status: int = 200) -> Response:
    return Response(dumps(value), status, media_type="application/json")
