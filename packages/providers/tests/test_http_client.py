"""The upstream client over real connections."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import ssl
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import pytest
import trustme

from tallygate.core.errors import ErrorClass, UpstreamError
from tallygate.providers.http import Timeouts, UpstreamRequest
from tallygate.providers.httpcore_client import HttpcoreClient
from tallygate.testing.fake_provider.app import FakeProvider
from tallygate.testing.server import Slot, eventually, running

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator
    from pathlib import Path

    from starlette.types import Receive, Scope, Send

pytestmark = pytest.mark.anyio

PATIENT = Timeouts(connect=5, first_byte=5, idle=5, total=5)


@pytest.fixture(scope="module")
def server() -> Iterator[tuple[Slot, str]]:
    slot = Slot()
    with running(slot) as url:
        yield slot, url


@pytest.fixture
def provider(server: tuple[Slot, str]) -> FakeProvider:
    provider = FakeProvider()
    server[0].app = provider
    return provider


@pytest.fixture
def url(server: tuple[Slot, str]) -> str:
    return server[1]


@asynccontextmanager
async def client(
    *addresses: str, allow_private: bool = True, trust: ssl.SSLContext | None = None
) -> AsyncIterator[HttpcoreClient]:
    """A client for which every name leads to the given addresses."""

    async def resolver(host: str, port: int) -> list[str]:
        assert port
        return list(addresses) if addresses else [host]

    made = HttpcoreClient(allow_private=allow_private, resolver=resolver, ssl_context=trust)
    try:
        yield made
    finally:
        await made.aclose()


def chat(url: str, script: str = "", *, stream: bool = False) -> UpstreamRequest:
    messages = [{"role": "user", "content": "hello"}]
    body = {"model": f"fake/{script}", "messages": messages, "stream": stream}
    return UpstreamRequest(
        method="POST", url=f"{url}/v1/chat/completions", body=json.dumps(body).encode()
    )


async def fetch(
    client: HttpcoreClient, request: UpstreamRequest, timeouts: Timeouts = PATIENT
) -> tuple[int, bytes]:
    async with client.stream(request, timeouts) as response:
        return response.status, await response.read()


async def test_a_request_arrives_as_it_was_made(provider: FakeProvider, url: str) -> None:
    request = UpstreamRequest(
        method="POST",
        url=f"{url}/v1/chat/completions",
        headers={"Authorization": "Bearer abc", "X-Extra": "1"},
        body=chat(url).body,
    )
    async with client() as http:
        status, body = await fetch(http, request)
    assert (status, json.loads(body)["object"]) == (200, "chat.completion")
    assert provider.last_request is not None
    headers = provider.last_request.headers
    assert (headers["authorization"], headers["x-extra"]) == ("Bearer abc", "1")
    assert headers["host"] == url.removeprefix("http://")
    assert headers["accept-encoding"] == "identity"


def test_a_credential_does_not_show_up_in_the_representation() -> None:
    request = UpstreamRequest(method="GET", url="http://a", headers={"a": "s3cret"}, body=b"s3cret")
    assert "s3cret" not in repr(request)


async def test_connections_are_reused(url: str) -> None:
    peers: set[object] = set()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        peers.add(scope["client"])
        await answer(send, 200, b"ok")

    with running(app) as other:
        async with client() as http:
            for _ in range(5):
                await fetch(http, UpstreamRequest(method="GET", url=other))
    assert len(peers) == 1


# Addresses


async def test_the_address_that_is_checked_is_the_one_that_is_used(
    provider: FakeProvider, url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DNS answers with a good address once, and with a metadata service ever after.

    This replaces the lookup of the operating system, so it would also catch a second lookup
    made inside a library.
    """
    port = int(url.rsplit(":", 1)[1])
    answers = iter(["127.0.0.1"])
    lookups: list[str] = []
    real = socket.getaddrinfo

    def getaddrinfo(host: str, *arguments: int, **named: int) -> object:
        if host != "provider.test":
            return real(host, *arguments, **named)
        lookups.append(host)
        address = (next(answers, "169.254.169.254"), port)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", address)]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    http = HttpcoreClient(allow_private=True)
    target = f"http://provider.test:{port}"
    assert (await fetch(http, chat(target)))[0] == 200
    assert lookups == ["provider.test"]
    await http.aclose()

    http = HttpcoreClient(allow_private=True)
    with pytest.raises(UpstreamError):
        await fetch(http, chat(target))
    await http.aclose()
    assert provider.stats.requests == 1


@pytest.mark.parametrize(
    "addresses",
    [
        ["127.0.0.1"],
        ["::ffff:127.0.0.1"],
        ["1.1.1.1", "127.0.0.1"],
        ["127.0.0.1", "1.1.1.1"],
    ],
)
async def test_a_private_address_is_refused(
    provider: FakeProvider, url: str, addresses: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    async with client(*addresses, allow_private=False) as http:
        with caplog.at_level(logging.WARNING), pytest.raises(UpstreamError) as caught:
            await fetch(http, chat(url))
    assert caught.value.error_class is ErrorClass.SERVER_ERROR
    assert not caught.value.may_be_billed
    assert "127.0.0.1" not in caught.value.message
    assert "127.0.0.1" in caplog.text
    assert provider.stats.requests == 0


@pytest.mark.parametrize(
    "host", ["127.1", "0x7f000001", "2130706433", "[::ffff:127.0.0.1]", "localhost"]
)
async def test_other_ways_to_write_this_machine_are_refused(host: str) -> None:
    http = HttpcoreClient()
    with pytest.raises(UpstreamError, match="may not connect"):
        await fetch(http, UpstreamRequest(method="GET", url=f"http://{host}:9/"))
    await http.aclose()


async def test_a_redirect_is_not_followed(provider: FakeProvider, url: str) -> None:
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        location = f"{url}/v1/models".encode()
        await answer(send, 307, b"", [(b"location", location)])

    with running(app) as elsewhere:
        async with client() as http:
            status, _ = await fetch(http, chat(elsewhere))
    assert status == 307
    assert provider.stats.requests == 0


async def test_a_proxy_from_the_environment_is_not_used(
    provider: FakeProvider, url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    async with client() as http:
        assert (await fetch(http, chat(url)))[0] == 200


async def test_the_next_address_is_tried_when_one_does_not_answer(
    provider: FakeProvider, url: str
) -> None:
    """The first address belongs to this machine too, but nothing listens on it."""
    async with client("::1", "127.0.0.1") as http:
        assert (await fetch(http, chat(url)))[0] == 200


# TLS


@pytest.fixture(scope="module")
def authority() -> trustme.CA:
    return trustme.CA()


@pytest.mark.parametrize(("name", "works"), [("provider.test", True), ("other.test", False)])
async def test_tls_checks_the_original_name(
    tmp_path: Path, authority: trustme.CA, name: str, *, works: bool
) -> None:
    """The connection goes to an address, but the certificate must be for the host name."""
    pem = tmp_path / "server.pem"
    authority.issue_cert(name).private_key_and_cert_chain_pem.write_to_path(pem)
    trust = ssl.create_default_context()
    authority.configure_trust(trust)
    provider = FakeProvider()
    with running(provider, certificate=pem) as url:
        port = url.rsplit(":", 1)[1]
        async with client("127.0.0.1", trust=trust) as http:
            request = chat(f"https://provider.test:{port}")
            if works:
                assert (await fetch(http, request))[0] == 200
            else:
                with pytest.raises(UpstreamError):
                    await fetch(http, request)
    assert provider.stats.requests == int(works)


async def test_tls_does_not_trust_unknown_authorities(
    tmp_path: Path, authority: trustme.CA
) -> None:
    pem = tmp_path / "server.pem"
    authority.issue_cert("provider.test").private_key_and_cert_chain_pem.write_to_path(pem)
    with running(FakeProvider(), certificate=pem) as url:
        port = url.rsplit(":", 1)[1]
        async with client("127.0.0.1") as http:
            with pytest.raises(UpstreamError):
                await fetch(http, chat(f"https://provider.test:{port}"))


# Timeouts and failures


async def failure(
    http: HttpcoreClient, request: UpstreamRequest, timeouts: Timeouts = PATIENT
) -> UpstreamError:
    with pytest.raises(UpstreamError) as caught:
        await fetch(http, request, timeouts)
    return caught.value


async def test_connect_timeout_covers_the_name_lookup() -> None:
    async def never(host: str, port: int) -> list[str]:
        await asyncio.sleep(60)
        return [host, str(port)]

    http = HttpcoreClient(resolver=never)
    quick = Timeouts(connect=0.05, first_byte=5, idle=5, total=5)
    error = await failure(http, UpstreamRequest(method="GET", url="http://a.test"), quick)
    await http.aclose()
    assert error.error_class is ErrorClass.TIMEOUT
    assert "reached" in error.message
    assert not error.may_be_billed


async def test_a_name_that_dns_cannot_hold_is_a_connection_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Python fails to encode it before asking DNS, with an error that is not an OSError.
    http = HttpcoreClient()
    error = await failure(http, UpstreamRequest(method="GET", url="http://api..provider.test"))
    await http.aclose()
    assert error.message == "The connection to the provider failed."
    assert "cannot look up api..provider.test" in caplog.text
    assert not error.may_be_billed


async def test_connect_timeout_when_every_connection_is_in_use(
    provider: FakeProvider, url: str
) -> None:
    http = HttpcoreClient(allow_private=True, max_connections=1)
    quick = Timeouts(connect=0.05, first_byte=5, idle=5, total=5)
    async with http.stream(chat(url, "stall_after=0", stream=True), PATIENT):
        error = await failure(http, chat(url), quick)
    await http.aclose()
    assert error.error_class is ErrorClass.OVERLOADED
    assert not error.may_be_billed


async def test_first_byte_timeout(provider: FakeProvider, url: str) -> None:
    quick = Timeouts(connect=5, first_byte=0.05, idle=5, total=5)
    async with client() as http:
        error = await failure(http, chat(url, "latency=30s"), quick)
    assert error.error_class is ErrorClass.TIMEOUT
    assert "did not answer" in error.message
    assert error.may_be_billed
    eventually(lambda: provider.stats.cancelled == 1)


async def test_first_byte_timeout_when_only_headers_arrive() -> None:
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await asyncio.sleep(60)

    quick = Timeouts(connect=5, first_byte=0.05, idle=5, total=5)
    with running(app) as url:
        async with client() as http:
            error = await failure(http, UpstreamRequest(method="GET", url=url), quick)
    assert "did not answer" in error.message


async def test_idle_timeout(provider: FakeProvider, url: str) -> None:
    quick = Timeouts(connect=5, first_byte=5, idle=0.05, total=5)
    async with client() as http:
        error = await failure(http, chat(url, "stall_after=2", stream=True), quick)
    assert error.error_class is ErrorClass.TIMEOUT
    assert "stopped answering" in error.message
    assert error.may_be_billed
    eventually(lambda: provider.stats.cancelled == 1)


async def test_total_timeout_for_a_stream_that_never_pauses(
    provider: FakeProvider, url: str
) -> None:
    quick = Timeouts(connect=5, first_byte=5, idle=5, total=0.1)
    async with client() as http:
        error = await failure(http, chat(url, "tokens=9999,gap=10ms", stream=True), quick)
    assert "took too long" in error.message
    eventually(lambda: provider.stats.cancelled == 1)


async def test_a_timeout_of_the_caller_is_not_taken_for_one_of_the_provider(
    provider: FakeProvider, url: str
) -> None:
    async with client() as http:
        with pytest.raises(TimeoutError):
            async with http.stream(chat(url), PATIENT):
                raise TimeoutError


async def test_leaving_early_cancels_the_request(provider: FakeProvider, url: str) -> None:
    async with client() as http:
        async with http.stream(chat(url, "stall_after=2", stream=True), PATIENT) as response:
            await anext(aiter(response.chunks()))
        eventually(lambda: provider.stats.cancelled == 1)


async def test_nothing_listens() -> None:
    with socket.create_server(("127.0.0.1", 0)) as unused:
        port = unused.getsockname()[1]
    async with client() as http:
        error = await failure(http, UpstreamRequest(method="GET", url=f"http://127.0.0.1:{port}"))
    assert error.error_class is ErrorClass.SERVER_ERROR
    assert not error.may_be_billed


async def test_a_connection_that_breaks_during_the_body(provider: FakeProvider, url: str) -> None:
    async with client() as http:
        error = await failure(http, chat(url, "drop_after=2", stream=True))
    assert error.error_class is ErrorClass.SERVER_ERROR
    assert error.may_be_billed


async def test_a_compressed_response_is_refused() -> None:
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await answer(send, 200, b"\x1f\x8b", [(b"content-encoding", b"gzip")])

    with running(app) as url:
        async with client() as http:
            error = await failure(http, UpstreamRequest(method="GET", url=url))
    assert error.error_class is ErrorClass.SERVER_ERROR


async def test_a_response_that_is_too_large(provider: FakeProvider, url: str) -> None:
    async with client() as http, http.stream(chat(url, "tokens=100"), PATIENT) as response:
        with pytest.raises(UpstreamError):
            await response.read(max_bytes=100)


async def answer(
    send: Send, status: int, body: bytes, headers: list[tuple[bytes, bytes]] | None = None
) -> None:
    headers = [*(headers or []), (b"content-length", str(len(body)).encode())]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})
