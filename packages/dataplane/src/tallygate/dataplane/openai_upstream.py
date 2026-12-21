"""Calls providers that speak the OpenAI format. Provider adapters will replace this."""

from __future__ import annotations

import logging
import re
from datetime import timedelta
from typing import TYPE_CHECKING

from pydantic import JsonValue, ValidationError
from pydantic_core import from_json

from tallygate.core.errors import ErrorClass, UpstreamError
from tallygate.core.openai.base import to_json
from tallygate.core.openai.chat import ChatCompletion, ChatCompletionRequest
from tallygate.dataplane.offload import offload
from tallygate.providers.http import UpstreamRequest

if TYPE_CHECKING:
    from tallygate.core.openai.embeddings import EmbeddingRequest
    from tallygate.dataplane.static_config import Target
    from tallygate.providers.http import UpstreamClient, UpstreamResponse

logger = logging.getLogger(__name__)

_MAX_ERROR_BYTES = 64 * 1024
_CLASSES = {
    401: ErrorClass.AUTH_ERROR,
    403: ErrorClass.AUTH_ERROR,
    # The deployment names a model or a URL that is not there. The caller cannot fix that.
    404: ErrorClass.SERVER_ERROR,
    408: ErrorClass.TIMEOUT,
    429: ErrorClass.RATE_LIMITED,
    503: ErrorClass.OVERLOADED,
    504: ErrorClass.TIMEOUT,
    529: ErrorClass.OVERLOADED,
}
_CODES = {
    "context_length_exceeded": ErrorClass.CONTEXT_LENGTH,
    "content_filter": ErrorClass.CONTENT_FILTERED,
}
_MESSAGES = {
    ErrorClass.RATE_LIMITED: "The provider's rate limit is used up.",
    ErrorClass.OVERLOADED: "The provider is overloaded.",
    ErrorClass.TIMEOUT: "The provider did not answer in time.",
    ErrorClass.SERVER_ERROR: "The provider failed to answer.",
    ErrorClass.AUTH_ERROR: "The provider refused the gateway's credential.",
}


async def chat(
    client: UpstreamClient, target: Target, request: ChatCompletionRequest, *, size: int
) -> ChatCompletion:
    """`size` is roughly how large the request is, in bytes."""
    body = await offload(lambda: _encode(request, target), size=size)
    async with client.stream(_post(target, "/chat/completions", body), target.timeouts) as response:
        answer = await _json_body(response, target)
    try:
        return await offload(lambda: ChatCompletion.model_validate_json(answer), size=len(answer))
    except ValidationError as error:
        problem = _not_understood(error, target)
    raise problem


async def embed(
    client: UpstreamClient, target: Target, request: EmbeddingRequest, *, size: int
) -> bytes:
    """Returns the provider's JSON as it is. Decoding a large batch of vectors and encoding it
    again takes long enough to hold up every other request."""
    body = await offload(lambda: _encode(request, target), size=size)
    async with client.stream(_post(target, "/embeddings", body), target.timeouts) as response:
        return await _json_body(response, target)


def _encode(request: ChatCompletionRequest | EmbeddingRequest, target: Target) -> bytes:
    return to_json(request.model_copy(update={"model": target.model}))


def _post(target: Target, path: str, body: bytes) -> UpstreamRequest:
    return UpstreamRequest(
        method="POST",
        url=target.upstream.base_url + path,
        headers={**target.upstream.headers, "Content-Type": "application/json"},
        body=body,
    )


async def _json_body(response: UpstreamResponse, target: Target) -> bytes:
    await _check(response, target, "application/json")
    return await response.read()


async def _check(response: UpstreamResponse, target: Target, content_type: str) -> None:
    """Raise unless this is a successful response of the right kind."""
    if response.status != 200:  # noqa: PLR2004
        raise await _failure(response, target)
    received = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    if received != content_type:
        logger.warning("provider %s sent %r", target.upstream.name, received)
        raise UpstreamError(
            ErrorClass.SERVER_ERROR, "The provider sent something other than an answer."
        )


async def _failure(response: UpstreamResponse, target: Target) -> UpstreamError:
    detail = _error_detail(await response.read(_MAX_ERROR_BYTES))
    code = detail.get("code")
    fallback = (
        ErrorClass.BAD_REQUEST if 400 <= response.status < 500 else ErrorClass.SERVER_ERROR  # noqa: PLR2004
    )
    error_class = (_CODES.get(code) if isinstance(code, str) else None) or _CLASSES.get(
        response.status, fallback
    )
    logger.warning(
        "provider %s answered %d (%s)", target.upstream.name, response.status, error_class
    )
    if error_class in _MESSAGES:
        return UpstreamError(
            error_class,
            _MESSAGES[error_class],
            retry_after=_retry_after(response.headers.get("retry-after", "")),
        )
    # The caller's own mistake, so the provider's explanation is for them.
    message, param = detail.get("message"), detail.get("param")
    return UpstreamError(
        error_class,
        message if isinstance(message, str) else "The provider refused the request.",
        param=param if isinstance(param, str) else None,
    )


def _error_detail(body: bytes) -> dict[str, JsonValue]:
    try:
        parsed: JsonValue = from_json(body)
    except ValueError:
        return {}
    detail = parsed.get("error") if isinstance(parsed, dict) else None
    return detail if isinstance(detail, dict) else {}


def _retry_after(value: str) -> timedelta | None:
    """Only the form in seconds. The other one, a date, is not used by model providers."""
    return timedelta(seconds=int(value)) if re.fullmatch(r"[0-9]{1,6}", value) else None


def _not_understood(error: ValidationError, target: Target) -> UpstreamError:
    places = [".".join(map(str, item["loc"])) for item in error.errors(include_input=False)[:3]]
    logger.warning("cannot read the answer of provider %s: %s", target.upstream.name, places)
    return UpstreamError(
        ErrorClass.SERVER_ERROR, "The provider sent an answer that the gateway cannot read."
    )
