"""Everything that can go wrong, and the one place that turns it into a reply.

Code raises a `GatewayError`. Nothing but `error_reply` decides what the client sees.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

from tallygate.core.openai.errors import ErrorDetail, ErrorResponse

if TYPE_CHECKING:
    from collections.abc import Mapping


class ErrorClass(StrEnum):
    """What went wrong at a provider. Retries and fallbacks depend on this, never on a status."""

    RATE_LIMITED = "rate_limited"
    OVERLOADED = "overloaded"
    TIMEOUT = "timeout"
    SERVER_ERROR = "server_error"
    AUTH_ERROR = "auth_error"
    BAD_REQUEST = "bad_request"
    CONTENT_FILTERED = "content_filtered"
    CONTEXT_LENGTH = "context_length"


class GatewayError(Exception):
    """An error with a message that is safe to show to the client."""

    status: int = 500
    error_type: str = "server_error"
    code: str | None = "internal_error"

    def __init__(
        self,
        message: str,
        *,
        param: str | None = None,
        retry_after: timedelta | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.param = param
        self.retry_after = retry_after
        self.headers = dict(headers or {})
        """More headers for the reply, such as how much of a limit is left."""


class InvalidRequestError(GatewayError):
    """The request is malformed. `param` names the field, such as `messages[0].role`."""

    status = 400
    error_type = "invalid_request_error"
    code = None


class AuthenticationError(GatewayError):
    """The gateway key is missing, unknown, expired or revoked."""

    status = 401
    error_type = "invalid_request_error"
    code = "invalid_api_key"


class BudgetExceededError(GatewayError):
    """A budget has no room. Not a 429, which the OpenAI SDKs would retry by themselves."""

    status = 402
    error_type = "insufficient_quota"
    code = "budget_exceeded"


class PermissionDeniedError(GatewayError):
    """The key is valid but may not do this."""

    status = 403
    error_type = "permission_error"
    code = "permission_denied"


class ModelNotFoundError(GatewayError):
    """No route has this alias, or this key may not see it."""

    status = 404
    error_type = "invalid_request_error"
    code = "model_not_found"

    def __init__(self, message: str) -> None:
        super().__init__(message, param="model")


class UnknownUrlError(GatewayError):
    """There is nothing at this address."""

    status = 404
    error_type = "invalid_request_error"
    code = "unknown_url"


class MethodNotAllowedError(GatewayError):
    """The address exists, but not for this HTTP method."""

    status = 405
    error_type = "invalid_request_error"
    code = "method_not_allowed"


class RequestTooLargeError(GatewayError):
    """The request body is above the gateway's limit."""

    status = 413
    error_type = "invalid_request_error"
    code = "request_too_large"


class RateLimitedError(GatewayError):
    """A gateway rate limit is used up."""

    status = 429
    error_type = "rate_limit_error"
    code = "rate_limit_exceeded"


class ServiceUnavailableError(GatewayError):
    """The gateway cannot serve this now, for a reason of its own."""

    status = 503
    error_type = "service_unavailable_error"
    code = "service_unavailable"


class LimitsUnavailableError(ServiceUnavailableError):
    """A limit or budget cannot be checked, and is set to refuse requests then."""

    code = "limits_unavailable"


class NotReadyError(ServiceUnavailableError):
    """The gateway has no config yet: not from the control plane, and none kept on disk."""

    code = "not_ready"


class RouteUnavailableError(ServiceUnavailableError):
    """The config has the model, but it could not be set up. The gateway's log says why."""

    code = "route_unavailable"


# A provider rejecting the gateway's own credential is 502: the caller's key is fine.
_UPSTREAM: dict[ErrorClass, tuple[int, str, str]] = {
    ErrorClass.RATE_LIMITED: (429, "rate_limit_error", "upstream_rate_limited"),
    ErrorClass.OVERLOADED: (503, "service_unavailable_error", "upstream_overloaded"),
    ErrorClass.TIMEOUT: (504, "server_error", "upstream_timeout"),
    ErrorClass.SERVER_ERROR: (502, "server_error", "upstream_error"),
    ErrorClass.AUTH_ERROR: (502, "server_error", "upstream_auth_error"),
    ErrorClass.BAD_REQUEST: (400, "invalid_request_error", "upstream_bad_request"),
    ErrorClass.CONTENT_FILTERED: (400, "invalid_request_error", "content_filter"),
    ErrorClass.CONTEXT_LENGTH: (400, "invalid_request_error", "context_length_exceeded"),
}


class UpstreamError(GatewayError):
    """A provider attempt failed. The client sees one only when no attempt is left."""

    def __init__(
        self,
        error_class: ErrorClass,
        message: str,
        *,
        param: str | None = None,
        retry_after: timedelta | None = None,
        may_be_billed: bool = True,
    ) -> None:
        super().__init__(message, param=param, retry_after=retry_after)
        self.error_class = error_class
        self.may_be_billed = may_be_billed
        """False only if the provider was never reached or answered with an error status
        (ADR 0010)."""
        self.status, self.error_type, self.code = _UPSTREAM[error_class]


@dataclass(frozen=True, slots=True)
class ErrorReply:
    """An HTTP response, before anything web-specific is involved."""

    status: int
    body: ErrorResponse
    headers: dict[str, str] = field(default_factory=dict)


def error_reply(error: Exception) -> ErrorReply:
    """The reply for any exception. Anything but a `GatewayError` stays anonymous."""
    if not isinstance(error, GatewayError):
        error = GatewayError("The gateway had an internal error.")
    headers = dict(error.headers)
    if error.retry_after is not None:
        # Rounded up, so that a client that waits this long is not early.
        headers["Retry-After"] = str(-(-error.retry_after // timedelta(seconds=1)))
    detail = ErrorDetail(
        message=error.message, type=error.error_type, param=error.param, code=error.code
    )
    return ErrorReply(error.status, ErrorResponse(error=detail), headers)
