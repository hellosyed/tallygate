"""What adapters for providers with JSON over HTTP and server-sent events have in common."""

from __future__ import annotations

import asyncio
import logging
import re
from abc import abstractmethod
from contextlib import aclosing, asynccontextmanager, suppress
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, ClassVar, Protocol, override

from pydantic import JsonValue, ValidationError
from pydantic_core import from_json

from tallygate.core.errors import ErrorClass, UpstreamError
from tallygate.providers.adapter import Answer, ProviderAdapter, StreamPart
from tallygate.providers.http import UpstreamRequest
from tallygate.providers.offload import INLINE_BYTES, offload
from tallygate.providers.sse import EventTooLargeError, SSEDecoder

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping

    from tallygate.core.openai.chat import ChatCompletionRequest
    from tallygate.providers.adapter import Deployment
    from tallygate.providers.http import Timeouts, UpstreamResponse
    from tallygate.providers.sse import ServerSentEvent

logger = logging.getLogger(__name__)

_MAX_ERROR_BYTES = 64 * 1024
_DRAIN_SECONDS = 0.5
_MESSAGES = {
    ErrorClass.RATE_LIMITED: "The provider's rate limit is used up.",
    ErrorClass.OVERLOADED: "The provider is overloaded.",
    ErrorClass.TIMEOUT: "The provider did not answer in time.",
    ErrorClass.SERVER_ERROR: "The provider failed to answer.",
    ErrorClass.AUTH_ERROR: "The provider refused the gateway's credential.",
}
"""For everything that is not the caller's mistake. The provider's own words stay in the log."""

STATUS_CLASSES = {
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


def class_of_status(status: int) -> ErrorClass:
    """What a status means if the provider does not say more."""
    is_callers_mistake = 400 <= status < 500  # noqa: PLR2004
    return STATUS_CLASSES.get(
        status, ErrorClass.BAD_REQUEST if is_callers_mistake else ErrorClass.SERVER_ERROR
    )


class ProviderFailedError(Exception):
    """The provider reported an error in the middle of a stream."""

    def __init__(self, status: int, detail: Mapping[str, JsonValue]) -> None:
        super().__init__(status)
        self.status = status
        self.detail = detail


class StreamReader(Protocol):
    """Turns the events of one stream into parts of an answer, in the OpenAI format.

    Raises `ValidationError` for an event that it cannot read.
    """

    @property
    def is_done(self) -> bool:
        """The provider has said everything. Anything else before the end is ignored."""
        ...

    @property
    def may_end(self) -> bool:
        """The answer is complete, even if the provider does not say so."""
        ...

    def read(self, event: ServerSentEvent) -> StreamPart | None:
        """What an event adds to the answer, if anything."""
        ...


class HttpAdapter(ProviderAdapter):
    chat_path: ClassVar[str]

    @abstractmethod
    def _headers(self) -> dict[str, str]:
        """With the credential."""

    @abstractmethod
    def _encode(
        self, request: ChatCompletionRequest, deployment: Deployment, *, stream: bool
    ) -> bytes:
        """The request in the provider's format. Runs in a thread when the request is large."""

    @abstractmethod
    def _decode(self, body: bytes) -> Answer:
        """The provider's answer as OpenAI JSON. Runs in a thread when the answer is large."""

    @abstractmethod
    def _reader(self, request: ChatCompletionRequest) -> StreamReader:
        """Reads the stream for this request."""

    @override
    async def chat(
        self, request: ChatCompletionRequest, deployment: Deployment, *, size: int
    ) -> Answer:
        body = await offload(lambda: self._encode(request, deployment, stream=False), size=size)
        answer = await self._send("POST", self.chat_path, deployment.timeouts, body)
        return await self._understand(lambda: self._decode(answer), size=len(answer))

    @override
    @asynccontextmanager
    async def stream(
        self, request: ChatCompletionRequest, deployment: Deployment, *, size: int
    ) -> AsyncGenerator[AsyncIterator[StreamPart]]:
        body = await offload(lambda: self._encode(request, deployment, stream=True), size=size)
        outgoing = self._request("POST", self.chat_path, body)
        async with self._client.stream(outgoing, deployment.timeouts) as response:
            await self._check(response, "text/event-stream")
            async with (
                aclosing(response.chunks()) as pieces,
                aclosing(self._parts(pieces, self._reader(request))) as parts,
            ):
                yield parts
                # A connection can be used again only when its response was read to the end.
                with suppress(TimeoutError, UpstreamError):
                    async with asyncio.timeout(_DRAIN_SECONDS):
                        async for _ in pieces:
                            pass

    async def _parts(
        self, pieces: AsyncIterator[bytes], reader: StreamReader
    ) -> AsyncGenerator[StreamPart]:
        decoder = SSEDecoder()
        async for piece in pieces:
            try:
                events = decoder.feed(piece)
            except EventTooLargeError as error:
                raise UpstreamError(
                    ErrorClass.SERVER_ERROR, "The provider sent an event that is too large."
                ) from error
            data: list[bytes] = []
            has_content = False
            usage = None
            service_tier = None
            problem = None
            try:
                for event in events:
                    part = (
                        reader.read(event)
                        if len(event.data) <= INLINE_BYTES
                        else await offload(partial(reader.read, event), size=len(event.data))
                    )
                    if part is not None:
                        data.append(part.data)
                        has_content = has_content or part.has_content
                        if part.usage is not None:
                            usage, service_tier = part.usage, part.service_tier
                    if reader.is_done:
                        break
            except (ProviderFailedError, ValidationError) as error:
                problem = self._explained(error)
            except UpstreamError as error:
                problem = error
            if data:
                # Together, because every write to the client costs more than the reading.
                yield StreamPart(
                    data=b"".join(data),
                    has_content=has_content,
                    usage=usage,
                    service_tier=service_tier,
                )
            if problem is not None:
                raise problem
            if reader.is_done:
                return
        if not reader.may_end:
            raise UpstreamError(ErrorClass.SERVER_ERROR, "The provider's answer ended too early.")

    async def _send(self, method: str, path: str, timeouts: Timeouts, body: bytes = b"") -> bytes:
        """The JSON that the provider answers with."""
        async with self._client.stream(self._request(method, path, body), timeouts) as response:
            await self._check(response, "application/json")
            return await response.read()

    def _request(self, method: str, path: str, body: bytes) -> UpstreamRequest:
        headers = {**self._endpoint.headers, **self._headers()}
        if body:
            headers["Content-Type"] = "application/json"
        return UpstreamRequest(
            method=method, url=self._endpoint.base_url + path, headers=headers, body=body
        )

    async def _check(self, response: UpstreamResponse, content_type: str) -> None:
        """Raise unless this is a successful response of the right kind."""
        if response.status != 200:  # noqa: PLR2004
            detail = error_detail(await response.read(_MAX_ERROR_BYTES))
            retry_after = _retry_after(response.headers.get("retry-after", ""))
            raise self._failure(response.status, detail, retry_after, may_be_billed=False)
        received = response.headers.get("content-type", "").partition(";")[0].strip().lower()
        if received != content_type:
            logger.warning("provider %s sent %r", self._endpoint.name, received)
            raise UpstreamError(
                ErrorClass.SERVER_ERROR, "The provider sent something other than an answer."
            )

    async def _understand[Result](self, read: Callable[[], Result], *, size: int) -> Result:
        """Read something from the provider. What cannot be read is the provider's fault."""
        try:
            return await offload(read, size=size)
        except (ProviderFailedError, ValidationError) as error:
            raise self._explained(error) from error

    def _explained(self, problem: ProviderFailedError | ValidationError) -> UpstreamError:
        if isinstance(problem, ProviderFailedError):
            # It had begun to answer, and may charge for that.
            return self._failure(problem.status, problem.detail, None, may_be_billed=True)
        details = problem.errors(include_input=False, include_url=False)[:3]
        # Only where, never what: the answer must not end up in a log.
        places = [".".join(map(str, item["loc"])) for item in details]
        logger.warning("cannot read the answer of provider %s: %s", self._endpoint.name, places)
        return UpstreamError(
            ErrorClass.SERVER_ERROR, "The provider sent an answer that the gateway cannot read."
        )

    def _failure(
        self,
        status: int,
        detail: Mapping[str, JsonValue],
        retry_after: timedelta | None,
        *,
        may_be_billed: bool,
    ) -> UpstreamError:
        error_class = self.classify_error(status, detail)
        logger.warning("provider %s answered %d (%s)", self._endpoint.name, status, error_class)
        if error_class in _MESSAGES:
            return UpstreamError(
                error_class,
                _MESSAGES[error_class],
                retry_after=retry_after,
                may_be_billed=may_be_billed,
            )
        # The caller's own mistake, so the provider's explanation is for them.
        message, param = detail.get("message"), detail.get("param")
        return UpstreamError(
            error_class,
            message if isinstance(message, str) else "The provider refused the request.",
            param=param if isinstance(param, str) else None,
            may_be_billed=may_be_billed,
        )


def error_detail(body: bytes) -> dict[str, JsonValue]:
    """The `error` object, which OpenAI and Anthropic both have."""
    try:
        parsed: JsonValue = from_json(body)
    except ValueError:
        return {}
    detail = parsed.get("error") if isinstance(parsed, dict) else None
    return detail if isinstance(detail, dict) else {}


def _retry_after(value: str) -> timedelta | None:
    """Only the form in seconds. The other one, a date, is not used by model providers."""
    return timedelta(seconds=int(value)) if re.fullmatch(r"[0-9]{1,6}", value) else None
