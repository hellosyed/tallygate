from __future__ import annotations

import json
from datetime import timedelta

import pytest

from tallygate.core.errors import (
    AuthenticationError,
    BudgetExceededError,
    ErrorClass,
    ErrorReply,
    GatewayError,
    InvalidRequestError,
    MethodNotAllowedError,
    ModelNotFoundError,
    PermissionDeniedError,
    RateLimitedError,
    RequestTooLargeError,
    UnknownUrlError,
    UpstreamError,
    error_reply,
)
from tallygate.core.openai.base import to_json
from tallygate.core.openai.errors import ErrorResponse


def body(reply: ErrorReply) -> object:
    return json.loads(to_json(reply.body))


@pytest.mark.parametrize(
    ("error", "status", "error_type", "code", "param"),
    [
        (
            InvalidRequestError("no", param="messages[0].role"),
            400,
            "invalid_request_error",
            None,
            "messages[0].role",
        ),
        (AuthenticationError("no"), 401, "invalid_request_error", "invalid_api_key", None),
        (BudgetExceededError("no"), 402, "insufficient_quota", "budget_exceeded", None),
        (PermissionDeniedError("no"), 403, "permission_error", "permission_denied", None),
        (UnknownUrlError("no"), 404, "invalid_request_error", "unknown_url", None),
        (MethodNotAllowedError("no"), 405, "invalid_request_error", "method_not_allowed", None),
        (RequestTooLargeError("no"), 413, "invalid_request_error", "request_too_large", None),
        (ModelNotFoundError("no"), 404, "invalid_request_error", "model_not_found", "model"),
        (RateLimitedError("no"), 429, "rate_limit_error", "rate_limit_exceeded", None),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else None,
)
def test_gateway_errors_render_as_openai_errors(
    error: GatewayError, status: int, error_type: str, code: str | None, param: str | None
) -> None:
    reply = error_reply(error)
    assert reply.status == status
    assert body(reply) == {
        "error": {"message": "no", "type": error_type, "param": param, "code": code}
    }


@pytest.mark.parametrize(
    ("error_class", "status", "error_type", "code"),
    [
        (ErrorClass.RATE_LIMITED, 429, "rate_limit_error", "upstream_rate_limited"),
        (ErrorClass.OVERLOADED, 503, "service_unavailable_error", "upstream_overloaded"),
        (ErrorClass.TIMEOUT, 504, "server_error", "upstream_timeout"),
        (ErrorClass.SERVER_ERROR, 502, "server_error", "upstream_error"),
        (ErrorClass.AUTH_ERROR, 502, "server_error", "upstream_auth_error"),
        (ErrorClass.BAD_REQUEST, 400, "invalid_request_error", "upstream_bad_request"),
        (ErrorClass.CONTENT_FILTERED, 400, "invalid_request_error", "content_filter"),
        (ErrorClass.CONTEXT_LENGTH, 400, "invalid_request_error", "context_length_exceeded"),
    ],
)
def test_every_kind_of_upstream_failure_has_a_reply(
    error_class: ErrorClass, status: int, error_type: str, code: str
) -> None:
    error = UpstreamError(error_class, "no", param="n")
    reply = error_reply(error)
    assert reply.status == error.status == status
    assert body(reply) == {
        "error": {"message": "no", "type": error_type, "param": "n", "code": code}
    }


def test_no_kind_of_upstream_failure_is_missing() -> None:
    statuses = {kind: error_reply(UpstreamError(kind, "no")).status for kind in ErrorClass}
    assert len(statuses) == 8
    # A provider refusing *our* credential must not tell callers that *their* key is bad.
    assert 401 not in statuses.values()


@pytest.mark.parametrize(
    ("wait", "header"),
    [
        (timedelta(seconds=30), "30"),
        (timedelta(milliseconds=1200), "2"),
        (timedelta(milliseconds=1), "1"),
        (timedelta(0), "0"),
    ],
)
def test_retry_after_is_whole_seconds_rounded_up(wait: timedelta, header: str) -> None:
    """Rounding down would invite a retry that is still too early."""
    for error in (
        RateLimitedError("no", retry_after=wait),
        UpstreamError(ErrorClass.RATE_LIMITED, "no", retry_after=wait),
    ):
        assert error_reply(error).headers == {"Retry-After": header}


def test_an_error_can_bring_headers() -> None:
    error = RateLimitedError("Wait.", retry_after=timedelta(seconds=2), headers={"x-left": "0"})
    assert error_reply(error).headers == {"x-left": "0", "Retry-After": "2"}


def test_no_retry_after_unless_known() -> None:
    assert error_reply(RateLimitedError("no")).headers == {}
    assert error_reply(BudgetExceededError("no")).headers == {}


def test_unexpected_exceptions_do_not_leak_details() -> None:
    reply = error_reply(RuntimeError("password=hunter2"))
    assert reply.status == 500
    assert b"hunter2" not in to_json(reply.body)
    assert body(reply) == {
        "error": {
            "message": "The gateway had an internal error.",
            "type": "server_error",
            "param": None,
            "code": "internal_error",
        }
    }


def test_provider_errors_keep_fields_we_do_not_know() -> None:
    raw = '{"error":{"message":"m","type":"t","param":null,"code":null,"misalignment":{"a":1}}}'
    assert json.loads(to_json(ErrorResponse.model_validate_json(raw))) == json.loads(raw)
