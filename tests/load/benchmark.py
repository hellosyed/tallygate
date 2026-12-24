"""Measures how much time the gateway adds, with each of two HTTP clients. Run it with `just load`.

It also measures a bare proxy, which uses the same server and the same client as the gateway but
passes everything on without looking at it. The gateway cannot be cheaper than that.

A generator sends requests at a fixed rate, however slow the answers are, first straight to the
fake provider and then through the gateway. The difference is the gateway's overhead. Everything
runs on this computer in separate processes, so the numbers are only good for comparing.

A last measurement is of the time added to each chunk of a stream. For that, a small provider writes
into every chunk when it sent it. The clock is the same in every process of one computer.

The clients take turns in every round, so that whatever else the computer is doing affects both.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.metadata import version
from itertools import chain
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING, override

import aiohttp
import httpcore2
import uvicorn
import uvloop

from tallygate.config import tokens
from tallygate.core.clock import SystemClock
from tallygate.core.errors import ErrorClass, UpstreamError
from tallygate.dataplane.app import Dataplane
from tallygate.dataplane.auth import Authenticator
from tallygate.dataplane.runtime import Current, build_runtime
from tallygate.providers.http import RawResponse, UpstreamClient, UpstreamRequest
from tallygate.providers.httpcore_client import HttpcoreClient
from tallygate.providers.sse import SSEDecoder
from tallygate.testing.server import eventually
from tallygate.testing.snapshots import Secrets, sending, snapshot_of

if TYPE_CHECKING:
    from collections.abc import Iterator

    from starlette.types import ASGIApp, Receive, Scope, Send

ROUNDS = 5
WARM_UP_SECONDS = 1
SECONDS = 5
CLIENTS = ("httpcore2", "aiohttp", "bare proxy")
PROMPT = "Tell me something about gateways, please. " * 50


@dataclass(frozen=True, slots=True)
class Scenario:
    title: str
    script: str
    rate: int
    stream: bool
    stamped: bool = False
    """Sent to the provider that writes the time into every chunk."""


SCENARIOS = {
    "chat": Scenario("Whole answers", "latency=300ms,tokens=100", 300, stream=False),
    "stream": Scenario("Streams of 50 chunks", "ttft=300ms,tokens=50,gap=10ms", 60, stream=True),
    "chunks": Scenario("Each chunk of a stream", "50-chunks-10ms", 60, stream=True, stamped=True),
}
STAMPED_CHUNKS = 50
STAMPED_GAP = 0.01
STAMP = re.compile(rb"at (\d+) ns")


# The provider that writes the time into every chunk


async def stamping_provider(scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] != "http":
        return
    while (await receive()).get("more_body"):
        pass
    headers = [(b"content-type", b"text/event-stream")]
    await send({"type": "http.response.start", "status": 200, "headers": headers})
    for _ in range(STAMPED_CHUNKS):
        await asyncio.sleep(STAMPED_GAP)
        await _send_chunk(send, {"content": f"quick at {time.monotonic_ns()} ns"}, None)
    await _send_chunk(send, {}, "stop")
    await send({"type": "http.response.body", "body": b"data: [DONE]\n\n"})


async def _send_chunk(send: Send, delta: dict[str, str], reason: str | None) -> None:
    choice = {"index": 0, "delta": delta, "finish_reason": reason}
    chunk = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "m"}
    data = json.dumps({**chunk, "choices": [choice]}, separators=(",", ":"))
    body = f"data: {data}\n\n".encode()
    await send({"type": "http.response.body", "body": body, "more_body": True})


# The gateway under test


class AiohttpClient(UpstreamClient):
    """Only for this comparison: it does not check addresses."""

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None

    @override
    async def _open(self, request: UpstreamRequest, connect_timeout: float) -> RawResponse:
        if self._session is None:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=1000),
                cookie_jar=aiohttp.DummyCookieJar(),
                auto_decompress=False,
            )
        try:
            response = await self._session.request(
                request.method,
                request.url,
                headers={"Accept-Encoding": "identity", **request.headers},
                data=request.body,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=None, connect=connect_timeout),
            )
        except aiohttp.ClientError as error:
            raise UpstreamError(ErrorClass.SERVER_ERROR, "The connection failed.") from error

        async def close() -> None:
            response.close()

        return RawResponse(
            status=response.status,
            headers={name.lower(): value for name, value in response.headers.items()},
            body=response.content.iter_any(),
            close=close,
        )

    @override
    async def aclose(self) -> None:
        if self._session is not None:
            await self._session.close()


def configuration(provider: str, stamping: str) -> str:
    documents = [
        f"apiVersion: tallygate.dev/v1alpha1\nkind: Provider\nmetadata: {{name: {name}}}\n"
        f"spec: {{type: fake, baseUrl: '{url}/v1'}}\n"
        for name, url in (("fake", provider), ("stamping", stamping))
    ]
    for name, scenario in SCENARIOS.items():
        documents += [
            f"apiVersion: tallygate.dev/v1alpha1\nkind: Deployment\nmetadata: {{name: {name}}}\n"
            f"spec: {{provider: {'stamping' if scenario.stamped else 'fake'}, "
            f"upstreamModel: 'fake/{scenario.script}', "
            "capabilities: [chat], maxOutputTokens: 1000, "
            "pricing: {inputUsdPerMillion: 0, outputUsdPerMillion: 0}}\n",
            f"apiVersion: tallygate.dev/v1alpha1\nkind: Route\nmetadata: {{name: {name}}}\n"
            f"spec: {{targets: [{{deployment: {name}}}]}}\n",
        ]
    return "---\n".join(documents)


def serve_gateway(client: str, port: int, provider: str, stamping: str) -> None:
    def new_client() -> UpstreamClient:
        return AiohttpClient() if client == "aiohttp" else HttpcoreClient(allow_private=True)

    if client == "bare proxy":
        proxy = bare_proxy(provider, stamping)
    else:
        # Every request carries a key, which the gateway checks as it would in production.
        secrets, key = Secrets(), tokens.issue("gateway key")
        snapshot = snapshot_of(configuration(provider, stamping), secrets, (key,))
        runtime = build_runtime(snapshot, secrets.keyring, SystemClock())
        current = Current(new_client, SystemClock(), runtime)
        authenticator = Authenticator(secrets.peppered, (), SystemClock())
        proxy = sending(key, Dataplane(current, authenticator, max_request_bytes=1024**2).app())

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] == "/cpu":
            await _send_cpu_seconds(send)
        else:
            await proxy(scope, receive, send)

    _serve(app, port)


def bare_proxy(provider: str, stamping: str) -> ASGIApp:
    pool = httpcore2.AsyncConnectionPool(max_connections=1000)

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        body = b""
        more = True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
        name = next(name for name in SCENARIOS if f'"model": "{name}"'.encode() in body)
        url = stamping if SCENARIOS[name].stamped else provider
        model = f'"fake/{SCENARIOS[name].script}"'
        body = body.replace(f'"{name}"'.encode(), model.encode(), 1)
        async with pool.stream(
            "POST",
            f"{url}/v1/chat/completions",
            headers={"Content-Length": str(len(body))},
            content=body,
        ) as response:
            await send({"type": "http.response.start", "status": response.status, "headers": []})
            async for piece in response.aiter_stream():
                await send({"type": "http.response.body", "body": piece, "more_body": True})
        await send({"type": "http.response.body"})

    return app


async def _send_cpu_seconds(send: Send) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": str(time.process_time()).encode()})


def _serve(app: ASGIApp, port: int) -> None:
    uvicorn.run(app, port=port, loop="uvloop", http="httptools", access_log=False, log_level=40)


# The load


@dataclass(frozen=True, slots=True)
class Run:
    p50: float
    p99: float
    cpu_ms: float
    """The gateway's processor time for each request."""


async def ask(
    session: aiohttp.ClientSession, url: str, body: bytes, *, stamped: bool
) -> list[float]:
    """Milliseconds until the first chunk with a word, or until the whole answer.

    If the chunks are stamped with the time they were sent, it is how long each one took instead.
    """
    start = time.perf_counter()
    first = None
    took: list[float] = []
    decoder = SSEDecoder()
    async with session.post(f"{url}/v1/chat/completions", data=body) as response:
        assert response.status == 200, await response.text()
        async for piece in response.content.iter_any():
            now = time.monotonic_ns()
            if stamped:
                sent = [STAMP.search(event.data) for event in decoder.feed(piece)]
                took += [(now - int(found[1])) / 1e6 for found in sent if found]
            if first is None and b"quick" in piece:
                first = time.perf_counter()
    end = time.perf_counter()
    assert first is not None
    if stamped:
        assert len(took) == STAMPED_CHUNKS
        return took
    return [((first if b'"stream": true' in body else end) - start) * 1000]


async def measure(url: str, name: str, *, direct: bool) -> Run:
    scenario = SCENARIOS[name]
    body = json.dumps(
        {
            "model": f"fake/{scenario.script}" if direct else name,
            "messages": [{"role": "user", "content": PROMPT}],
            "stream": scenario.stream,
        }
    ).encode()

    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=0)) as session:

        async def cpu_seconds() -> float:
            if direct:
                return 0.0
            async with session.get(f"{url}/cpu") as response:
                return float(await response.text())

        async def send_for(seconds: int) -> list[float]:
            start = time.perf_counter()
            tasks = []
            for index in range(scenario.rate * seconds):
                await asyncio.sleep(start + index / scenario.rate - time.perf_counter())
                tasks.append(asyncio.create_task(ask(session, url, body, stamped=scenario.stamped)))
            return list(chain.from_iterable(await asyncio.gather(*tasks)))

        await send_for(WARM_UP_SECONDS)
        before = await cpu_seconds()
        samples = sorted(await send_for(SECONDS))
        cpu = await cpu_seconds() - before
    count = len(samples)
    return Run(
        samples[count // 2], samples[count * 99 // 100], cpu * 1000 / (scenario.rate * SECONDS)
    )


# Putting it together


def free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port: int = listener.getsockname()[1]
        return port


@contextmanager
def process(*command: str | Path, port: int) -> Iterator[None]:
    child = subprocess.Popen(command, stdout=subprocess.DEVNULL)  # noqa: S603  # Our own command.

    def is_listening() -> bool:
        assert child.poll() is None, "a server stopped at the start"
        with socket.socket() as probe:
            return probe.connect_ex(("127.0.0.1", port)) == 0

    try:
        eventually(is_listening)
        yield
    finally:
        child.terminate()
        child.wait(10)


def command_output(*command: str) -> str:
    result = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603
    return result.stdout.strip()


def machine() -> str:
    lines = [f"{platform.system()} {platform.machine()}, Python {platform.python_version()}"]
    if sys.platform == "darwin":
        lines.append(command_output("/usr/sbin/sysctl", "-n", "machdep.cpu.brand_string"))
        lines.append("swap: " + command_output("/usr/sbin/sysctl", "-n", "vm.swapusage"))
    lines.append(f"{os.cpu_count()} cores, load average {os.getloadavg()[0]:.1f}")
    names = ("httpcore2", "aiohttp", "uvicorn", "uvloop", "starlette")
    lines.append(", ".join(f"{name} {version(name)}" for name in names))
    return "\n".join(lines)


def spread(values: list[float]) -> str:
    return f"{median(values):6.2f} ({min(values):.2f} to {max(values):.2f})"


def report(scenario: Scenario, direct: list[Run], through: dict[str, list[Run]]) -> None:
    print(f"\n{scenario.title}, {scenario.rate} requests per second: {scenario.script}")
    print("Milliseconds added, as the median and the range of the rounds")
    for client, runs in through.items():
        pairs = list(zip(runs, direct, strict=True))
        print(f"  {client}")
        # The provider's own timers make the end of a stream vary more than the gateway does.
        what = "whole answer"
        if scenario.stream:
            what = "each chunk" if scenario.stamped else "first word"
        print(f"    {what} p50".ljust(22), spread([r.p50 - d.p50 for r, d in pairs]))
        print(f"    {what} p99".ljust(22), spread([r.p99 - d.p99 for r, d in pairs]))
        print("    processor time".ljust(22), spread([run.cpu_ms for run in runs]))


def main() -> None:
    print(machine())
    port = free_port()
    provider = f"http://127.0.0.1:{port}"
    ports = {client: free_port() for client in CLIENTS}
    stamping_port = free_port()
    stamping = f"http://127.0.0.1:{stamping_port}"
    tallygate = Path(sys.executable).with_name("tallygate")

    def gateway(client: str) -> tuple[str | Path, ...]:
        return sys.executable, __file__, client, str(ports[client]), provider, stamping

    with (
        process(tallygate, "fake-provider", "--port", str(port), port=port),
        process(sys.executable, __file__, "stamping", str(stamping_port), port=stamping_port),
        process(*gateway("httpcore2"), port=ports["httpcore2"]),
        process(*gateway("aiohttp"), port=ports["aiohttp"]),
        process(*gateway("bare proxy"), port=ports["bare proxy"]),
    ):
        for name, scenario in SCENARIOS.items():
            direct: list[Run] = []
            through: dict[str, list[Run]] = {client: [] for client in CLIENTS}
            for number in range(ROUNDS):
                url = stamping if scenario.stamped else provider
                direct.append(uvloop.run(measure(url, name, direct=True)))
                # The order changes too, in case a later one has it easier.
                first = number % len(CLIENTS)
                for client in CLIENTS[first:] + CLIENTS[:first]:
                    url = f"http://127.0.0.1:{ports[client]}"
                    through[client].append(uvloop.run(measure(url, name, direct=False)))
            report(scenario, direct, through)
    print(f"\nload average at the end {os.getloadavg()[0]:.1f}")


if __name__ == "__main__":
    if sys.argv[1:2] == ["stamping"]:
        _serve(stamping_provider, int(sys.argv[2]))
    elif sys.argv[1:]:
        serve_gateway(sys.argv[1], int(sys.argv[2]), *sys.argv[3:])
    else:
        main()
