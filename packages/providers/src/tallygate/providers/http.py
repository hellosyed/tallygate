"""Calls to providers: one small interface, and the timeouts every implementation shares."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from tallygate.core.errors import ErrorClass, UpstreamError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping

DEFAULT_MAX_BODY_BYTES = 100 * 1024 * 1024


@dataclass(frozen=True, slots=True, kw_only=True)
class Timeouts:
    """All in seconds."""

    connect: float
    """To get a connection: waiting for a free one, looking up the name and connecting. A TLS
    handshake may take this long again."""
    first_byte: float
    """From the start of the request to the first byte of the response body."""
    idle: float
    """Between two pieces of the body after that."""
    total: float
    """For everything, including the time the caller takes to handle the response."""


@dataclass(frozen=True, slots=True, kw_only=True)
class UpstreamRequest:
    method: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    """Often holds a credential, so it is left out of the representation."""
    body: bytes = field(default=b"", repr=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class RawResponse:
    """What an implementation returns once it has the response headers."""

    status: int
    headers: Mapping[str, str]
    """The names are in lower case."""
    body: AsyncIterator[bytes]
    close: Callable[[], Awaitable[None]]


class UpstreamResponse:
    def __init__(self, raw: RawResponse, first_byte_by: float, idle: float) -> None:
        self.status = raw.status
        self.headers = raw.headers
        self._body = raw.body
        self._first_byte_by = first_byte_by
        self._idle = idle

    async def chunks(self) -> AsyncGenerator[bytes]:
        """The body as it arrives. Can be used once.

        There is one timeout for all pieces, and it is off while the caller works on one. A new
        timeout for each piece would cost more than reading the piece.
        """
        now = asyncio.get_running_loop().time
        limit = asyncio.timeout_at(self._first_byte_by)
        problem = "did not answer in time"
        try:
            async with limit:
                chunk = await anext(self._body, None)
                problem = "stopped answering"
                while chunk is not None:
                    limit.reschedule(None)
                    yield chunk
                    limit.reschedule(now() + self._idle)
                    chunk = await anext(self._body, None)
        except TimeoutError as error:
            if not limit.expired():
                raise
            raise UpstreamError(ErrorClass.TIMEOUT, f"The provider {problem}.") from error

    async def read(self, max_bytes: int = DEFAULT_MAX_BODY_BYTES) -> bytes:
        """The whole body."""
        chunks: list[bytes] = []
        size = 0
        async for chunk in self.chunks():
            size += len(chunk)
            if size > max_bytes:
                raise UpstreamError(
                    ErrorClass.SERVER_ERROR, "The provider's response is too large."
                )
            chunks.append(chunk)
        return b"".join(chunks)


class UpstreamClient(ABC):
    """Sends requests over pooled connections. Every failure is an `UpstreamError`.

    Redirects are not followed, and proxies and credentials from the environment are not used:
    either could take a request somewhere that was never checked.
    """

    @asynccontextmanager
    async def stream(
        self, request: UpstreamRequest, timeouts: Timeouts
    ) -> AsyncGenerator[UpstreamResponse]:
        """Send a request. Leaving the block early closes the connection, which is how a
        provider learns that nobody is waiting for the rest."""
        first_byte_by = asyncio.get_running_loop().time() + timeouts.first_byte
        async with _limit(asyncio.timeout(timeouts.total), "took too long"):
            async with _limit(asyncio.timeout_at(first_byte_by), "did not answer in time"):
                raw = await self._open(request, timeouts.connect)
            try:
                encoding = raw.headers.get("content-encoding", "identity")
                if encoding.lower() != "identity":
                    raise UpstreamError(
                        ErrorClass.SERVER_ERROR,
                        "The provider compressed its response without being asked.",
                    )
                yield UpstreamResponse(raw, first_byte_by, timeouts.idle)
            finally:
                await raw.close()

    @abstractmethod
    async def _open(self, request: UpstreamRequest, connect_timeout: float) -> RawResponse:
        """Send a request and wait for the response headers.

        Raises only `UpstreamError`, here and from the body. Must ask for `identity` encoding.
        """

    @abstractmethod
    async def aclose(self) -> None:
        """Close every connection."""


@asynccontextmanager
async def _limit(limit: asyncio.Timeout, problem: str) -> AsyncGenerator[None]:
    try:
        async with limit:
            yield
    except TimeoutError as error:
        if not limit.expired():
            raise
        raise UpstreamError(ErrorClass.TIMEOUT, f"The provider {problem}.") from error
