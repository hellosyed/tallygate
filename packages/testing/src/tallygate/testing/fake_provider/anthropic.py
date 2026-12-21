"""The Anthropic format: messages. Written from its API documentation of 2026-12-21."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tallygate.testing.fake_provider.wire import Answer, BadRequestError, Body, dumps, text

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

    @property
    def _stop_reason(self) -> str:
        return "max_tokens" if self._answer.cut_short else "end_turn"

    def whole(self) -> JsonValue:
        return {
            **self._common,
            "content": [{"type": "text", "text": self._answer.text}],
            "stop_reason": self._stop_reason,
            "stop_sequence": None,
            "usage": {
                "input_tokens": self._answer.input_tokens,
                "output_tokens": len(self._answer.words),
            },
        }

    def opening(self) -> bytes:
        message: JsonValue = {
            **self._common,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": self._answer.input_tokens, "output_tokens": 1},
        }
        block: JsonValue = {"type": "text", "text": ""}
        return (
            _event("message_start", {"message": message})
            + _event("content_block_start", {"index": 0, "content_block": block})
            + _event("ping", {})
        )

    def token(self, text: str) -> bytes:
        delta: JsonValue = {"type": "text_delta", "text": text}
        return _event("content_block_delta", {"index": 0, "delta": delta})

    def closing(self) -> bytes:
        delta: JsonValue = {"stop_reason": self._stop_reason, "stop_sequence": None}
        usage: JsonValue = {"output_tokens": len(self._answer.words)}
        return (
            _event("content_block_stop", {"index": 0})
            + _event("message_delta", {"delta": delta, "usage": usage})
            + _event("message_stop", {})
        )

    def failure(self) -> bytes:
        detail: JsonValue = {"type": "overloaded_error", "message": "Overloaded"}
        return _event("error", {"error": detail})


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
