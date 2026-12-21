"""The Anthropic format: messages. Written from its API documentation of 2026-12-21."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tallygate.testing.fake_provider.rules import signature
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

_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    402: "billing_error",
    403: "permission_error",
    404: "not_found_error",
    409: "conflict_error",
    413: "request_too_large",
    429: "rate_limit_error",
    504: "timeout_error",
    529: "overloaded_error",
}


class Messages:
    def __init__(self, request: Body, answer: Answer) -> None:
        self._answer = answer
        self._common: Body = {
            "id": "msg_fake",
            "type": "message",
            "role": "assistant",
            "model": text(request, "model"),
        }
        self._signature = signature(request, [], len(messages(request)))
        self._text_index = 1 if answer.thinking else 0

    @property
    def _stop_reason(self) -> str:
        if self._answer.calls:
            return "tool_use"
        return "max_tokens" if self._answer.cut_short else "end_turn"

    @property
    def _usage(self) -> Body:
        usage: Body = {"output_tokens": self._answer.output_tokens}
        if self._answer.thinking:
            usage["output_tokens_details"] = {"thinking_tokens": self._answer.thinking}
        return usage

    def whole(self) -> JsonValue:
        content: list[JsonValue] = []
        if self._answer.thinking:
            # The text of the thinking is empty unless a request asks for a summary.
            content.append({"type": "thinking", "thinking": "", "signature": self._signature})
        if self._answer.words:
            content.append({"type": "text", "text": self._answer.text})
        content += [_use(call, call.arguments) for call in self._answer.calls]
        return {
            **self._common,
            "content": content,
            "stop_reason": self._stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": self._answer.input_tokens, **self._usage},
        }

    def opening(self) -> bytes:
        message: JsonValue = {
            **self._common,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": self._answer.input_tokens, "output_tokens": 1},
        }
        events = _event("message_start", {"message": message}) + _event("ping", {})
        if self._answer.thinking:
            empty: JsonValue = {"type": "thinking", "thinking": "", "signature": ""}
            events += _block(0, empty, {"type": "signature_delta", "signature": self._signature})
        if self._answer.words:
            block: JsonValue = {"type": "text", "text": ""}
            events += _event(
                "content_block_start", {"index": self._text_index, "content_block": block}
            )
        return events

    def token(self, text: str) -> bytes:
        delta: JsonValue = {"type": "text_delta", "text": text}
        return _event("content_block_delta", {"index": self._text_index, "delta": delta})

    def closing(self) -> bytes:
        events = b""
        index = self._text_index
        if self._answer.words:
            events += _event("content_block_stop", {"index": index})
            index += 1
        for number, call in enumerate(self._answer.calls, index):
            arguments = dumps(call.arguments).decode()
            # In two pieces, so that neither is valid by itself. None if there are no arguments.
            pieces = [arguments[:3], arguments[3:]] if call.arguments else []
            deltas: list[JsonValue] = [
                {"type": "input_json_delta", "partial_json": piece} for piece in ["", *pieces]
            ]
            events += _block(number, _use(call, {}), *deltas)
        delta: JsonValue = {"stop_reason": self._stop_reason, "stop_sequence": None}
        return (
            events
            + _event("message_delta", {"delta": delta, "usage": self._usage})
            + _event("message_stop", {})
        )

    def failure(self) -> bytes:
        detail: JsonValue = {"type": "overloaded_error", "message": "Overloaded"}
        return _event("error", {"error": detail})


def _use(call: Call, arguments: Body) -> JsonValue:
    return {"type": "tool_use", "id": call.id, "name": call.name, "input": arguments}


def _block(index: int, start: JsonValue, *deltas: JsonValue) -> bytes:
    return (
        _event("content_block_start", {"index": index, "content_block": start})
        + b"".join(
            _event("content_block_delta", {"index": index, "delta": delta}) for delta in deltas
        )
        + _event("content_block_stop", {"index": index})
    )


def calls(request: Body, count: int) -> list[Call]:
    """The first tools of the request, unless it already has their results."""
    said = objects(messages(request))
    last = next((item for item in reversed(said) if item.get("role") != "system"), {})
    if any(block.get("type") == "tool_result" for block in objects(last.get("content"))):
        return []
    return [
        Call(f"toolu_{len(said)}_{index}", text(tool, "name"), arguments)
        for index, tool in enumerate(objects(request.get("tools"))[:count])
        if isinstance(arguments := example(tool.get("input_schema")), dict)
    ]


def _event(name: str, data: Body) -> bytes:
    return b"event: " + name.encode() + b"\ndata: " + dumps({"type": name, **data}) + b"\n\n"


def output_limit(request: Body) -> int:
    limit = request.get("max_tokens")
    if not isinstance(limit, int):
        raise BadRequestError("max_tokens: Field required")
    return limit


def error(status: int, message: str) -> JsonValue:
    kind = _ERROR_TYPES.get(status, "api_error")
    return {
        "type": "error",
        "error": {"type": kind, "message": message},
        "request_id": "req_fake",
    }
