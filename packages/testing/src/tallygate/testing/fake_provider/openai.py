"""The OpenAI format: chat completions and embeddings."""

from __future__ import annotations

import base64
import random
import struct
from typing import TYPE_CHECKING

from tallygate.testing.fake_provider.wire import (
    Answer,
    BadRequestError,
    Body,
    Call,
    dumps,
    example,
    messages,
    objects,
    text,
)

if TYPE_CHECKING:
    from pydantic import JsonValue

_CREATED = 1_766_275_200
_ERROR_TYPES = {429: "rate_limit_error"}


class ChatCompletions:
    def __init__(self, request: Body, answer: Answer) -> None:
        self._answer = answer
        self._common: Body = {
            "id": "chatcmpl-fake",
            "created": _CREATED,
            "model": text(request, "model"),
        }
        options = request.get("stream_options")
        self._send_usage = isinstance(options, dict) and options.get("include_usage") is True

    @property
    def _finish_reason(self) -> str:
        if self._answer.calls:
            return "tool_calls"
        return "length" if self._answer.cut_short else "stop"

    @property
    def _usage(self) -> JsonValue:
        prompt, completion = self._answer.input_tokens, len(self._answer.words)
        return {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        }

    def whole(self) -> JsonValue:
        message: Body = {
            "role": "assistant",
            "content": self._answer.text or None,
            "refusal": None,
        }
        if self._answer.calls:
            message["tool_calls"] = [_call(call) for call in self._answer.calls]
        return {
            **self._common,
            "object": "chat.completion",
            "choices": [{"index": 0, "message": message, "finish_reason": self._finish_reason}],
            "usage": self._usage,
        }

    def _chunk(self, choices: JsonValue, usage: JsonValue = None) -> bytes:
        chunk: Body = {**self._common, "object": "chat.completion.chunk", "choices": choices}
        if self._send_usage:
            chunk["usage"] = usage
        return b"data: " + dumps(chunk) + b"\n\n"

    def _delta(self, delta: JsonValue, finish_reason: str | None = None) -> bytes:
        return self._chunk([{"index": 0, "delta": delta, "finish_reason": finish_reason}])

    def opening(self) -> bytes:
        return self._delta({"role": "assistant", "content": ""})

    def token(self, text: str) -> bytes:
        return self._delta({"content": text})

    def closing(self) -> bytes:
        usage = self._chunk([], self._usage) if self._send_usage else b""
        calls = b"".join(
            self._delta({"tool_calls": [{"index": index, **_call(call)}]})
            for index, call in enumerate(self._answer.calls)
        )
        return calls + self._delta({}, self._finish_reason) + usage + b"data: [DONE]\n\n"

    def failure(self) -> bytes:
        return b"data: " + dumps(error(500, "The fake provider was told to break.")) + b"\n\n"


def _call(call: Call) -> Body:
    function: JsonValue = {"name": call.name, "arguments": dumps(call.arguments).decode()}
    return {"id": call.id, "type": "function", "function": function}


def calls(request: Body, count: int) -> list[Call]:
    """The first tools of the request, unless it already has their results."""
    said = objects(messages(request))
    if said and said[-1].get("role") == "tool":
        return []
    functions = [tool.get("function") for tool in objects(request.get("tools"))[:count]]
    return [
        Call(f"call_{len(said)}_{index}", text(function, "name"), arguments)
        for index, function in enumerate(functions)
        if isinstance(function, dict)
        and isinstance(arguments := example(function.get("parameters")), dict)
    ]


def output_limit(request: Body) -> int | None:
    limits = [request.get("max_completion_tokens"), request.get("max_tokens")]
    return next((limit for limit in limits if isinstance(limit, int)), None)


def error(status: int, message: str) -> JsonValue:
    kind = _ERROR_TYPES.get(status) or (
        "server_error" if status >= 500 else "invalid_request_error"  # noqa: PLR2004
    )
    return {"error": {"message": message, "type": kind, "param": None, "code": None}}


def embeddings(request: Body) -> JsonValue:
    """Vectors that depend only on the input, so that equal texts are equal."""
    given = request.get("input")
    one = isinstance(given, str) or (
        isinstance(given, list) and bool(given) and isinstance(given[0], int)
    )
    inputs = [given] if one else given
    if not isinstance(inputs, list) or not inputs:
        raise BadRequestError("input must be a text or a list")
    size = request.get("dimensions", 1536)
    if not isinstance(size, int) or size < 1:
        raise BadRequestError("dimensions must be a whole number above 0")
    data: list[JsonValue] = []
    for index, item in enumerate(inputs):
        source = random.Random(repr(item))  # noqa: S311  # Not for secrets.
        packed = struct.pack(f"<{size}f", *(source.uniform(-1, 1) for _ in range(size)))
        vector: JsonValue = (
            base64.b64encode(packed).decode()
            if request.get("encoding_format") == "base64"
            else list(struct.unpack(f"<{size}f", packed))
        )
        data.append({"object": "embedding", "index": index, "embedding": vector})
    used = sum(len(item.split()) if isinstance(item, str) else 1 for item in inputs)
    return {
        "object": "list",
        "model": text(request, "model"),
        "data": data,
        "usage": {"prompt_tokens": used, "total_tokens": used},
    }


def models() -> JsonValue:
    model: JsonValue = {
        "id": "fake/",
        "object": "model",
        "created": _CREATED,
        "owned_by": "tallygate",
    }
    return {"object": "list", "data": [model]}
