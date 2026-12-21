"""The upstream client on `httpcore2`, the connection layer of `httpx2` (ADR 0003)."""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import AsyncGenerator, AsyncIterable, Awaitable, Callable, Iterable
from contextlib import contextmanager
from typing import TYPE_CHECKING, override
from urllib.parse import urlsplit

import httpcore2

from tallygate.core.errors import ErrorClass, UpstreamError
from tallygate.providers.addresses import ForbiddenAddressError, check_address
from tallygate.providers.http import RawResponse, UpstreamClient, UpstreamRequest

if TYPE_CHECKING:
    import ssl
    from collections.abc import Iterator

type Resolver = Callable[[str, int], Awaitable[list[str]]]
"""Turns a host name into addresses, best first."""

logger = logging.getLogger(__name__)


async def resolve(host: str, port: int) -> list[str]:
    """Ask the operating system."""
    loop = asyncio.get_running_loop()
    found = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(address[0]) for *_, address in found))


class CheckedBackend(httpcore2.AsyncNetworkBackend):
    """Looks a name up once, checks every address, and connects to one that was checked.

    The rest of `httpcore2` still knows the original host name and uses it for TLS.
    """

    def __init__(self, *, allow_private: bool, resolver: Resolver = resolve) -> None:
        self._allow_private = allow_private
        self._resolve = resolver
        self._network = httpcore2.AnyIOBackend()

    @override
    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore2.SOCKET_OPTION] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        try:
            async with asyncio.timeout_at(deadline):
                addresses = await self._resolve(host, port)
        except TimeoutError as error:
            raise httpcore2.ConnectTimeout(f"looking up {host} took too long") from error
        except OSError as error:
            raise httpcore2.ConnectError(f"cannot look up {host}") from error
        # One bad address is enough to refuse. A name that leads to both kinds is suspicious.
        for address in addresses:
            check_address(address, allow_private=self._allow_private)
        problem: Exception = httpcore2.ConnectError(f"{host} has no address")
        for tried, address in enumerate(addresses):
            # An address that never answers may only use its share of the time.
            share = (
                None
                if deadline is None
                else max(0.0, deadline - loop.time()) / (len(addresses) - tried)
            )
            try:
                return await self._network.connect_tcp(
                    address, port, share, local_address, socket_options
                )
            except (httpcore2.ConnectError, httpcore2.ConnectTimeout) as error:
                problem = error
        raise problem

    @override
    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore2.SOCKET_OPTION] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        raise ForbiddenAddressError("providers are not reached over Unix sockets")

    @override
    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class HttpcoreClient(UpstreamClient):
    """HTTP/1.1 with keep-alive. Use one client per provider, so that one that hangs cannot take
    all connections from the others."""

    def __init__(
        self,
        *,
        allow_private: bool = False,
        max_connections: int = 1000,
        ssl_context: ssl.SSLContext | None = None,
        resolver: Resolver = resolve,
    ) -> None:
        self._pool = httpcore2.AsyncConnectionPool(
            ssl_context=ssl_context or httpcore2.default_ssl_context(),
            max_connections=max_connections,
            keepalive_expiry=30.0,
            network_backend=CheckedBackend(allow_private=allow_private, resolver=resolver),
        )

    @override
    async def _open(self, request: UpstreamRequest, connect_timeout: float) -> RawResponse:
        url = urlsplit(request.url)
        headers = {
            "Host": url.netloc,
            "Accept-Encoding": "identity",
            "Content-Length": str(len(request.body)),
            **request.headers,
        }
        with _translated(url.hostname):
            response = await self._pool.handle_async_request(
                httpcore2.Request(
                    request.method,
                    request.url,
                    headers=list(headers.items()),
                    content=request.body,
                    extensions={"timeout": {"pool": connect_timeout, "connect": connect_timeout}},
                )
            )
        body = _body(response, url.hostname)

        async def close() -> None:
            await body.aclose()
            await response.aclose()

        return RawResponse(
            status=response.status,
            headers={
                name.decode("latin-1").lower(): value.decode("latin-1")
                for name, value in response.headers
            },
            body=body,
            close=close,
        )

    @override
    async def aclose(self) -> None:
        await self._pool.aclose()


async def _body(response: httpcore2.Response, host: str | None) -> AsyncGenerator[bytes]:
    assert isinstance(response.stream, AsyncIterable)  # noqa: S101  # Narrows a union.
    with _translated(host):
        async for chunk in response.stream:
            yield chunk


@contextmanager
def _translated(host: str | None) -> Iterator[None]:
    """Turn every error into an `UpstreamError`. The details are for the log only."""
    try:
        yield
    except ForbiddenAddressError as error:
        logger.warning("refused to connect to %s: %s", host, error)
        raise UpstreamError(
            ErrorClass.SERVER_ERROR, "The gateway may not connect to the provider's address."
        ) from error
    except httpcore2.PoolTimeout as error:
        raise UpstreamError(
            ErrorClass.OVERLOADED, "Too many requests to the provider are in progress."
        ) from error
    except httpcore2.TimeoutException as error:
        raise UpstreamError(
            ErrorClass.TIMEOUT, "The provider could not be reached in time."
        ) from error
    except (httpcore2.NetworkError, httpcore2.ProtocolError) as error:
        logger.warning("connection to %s failed: %s: %s", host, type(error).__name__, error)
        raise UpstreamError(
            ErrorClass.SERVER_ERROR, "The connection to the provider failed."
        ) from error
