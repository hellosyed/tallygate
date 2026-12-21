"""Measures how much time the gateway adds, with each of two HTTP clients. Run it with `just load`.

A generator sends requests at a fixed rate, however slow the answers are, first straight to the
fake provider and then through the gateway. The difference is the gateway's overhead. Everything
runs on this computer in separate processes, so the numbers are only good for comparing.

The clients take turns in every round, so that whatever else the computer is doing affects both.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING, override

import aiohttp
import uvicorn
import uvloop

from tallygate.core.clock import SystemClock
from tallygate.core.errors import ErrorClass, UpstreamError
from tallygate.dataplane.app import Dataplane
from tallygate.dataplane.static_config import read_config
from tallygate.providers.http import RawResponse, UpstreamClient, UpstreamRequest
from tallygate.providers.httpcore_client import HttpcoreClient
from tallygate.testing.server import eventually

if TYPE_CHECKING:
    from collections.abc import Iterator

    from starlette.types import ASGIApp, Receive, Scope, Send

ROUNDS = 5
WARM_UP_SECONDS = 1
SECONDS = 5
CLIENTS = ("httpcore2", "aiohttp")
PROMPT = "Tell me something about gateways, please. " * 50


@dataclass(frozen=True, slots=True)
class Scenario:
    title: str
    script: str
    rate: int
    stream: bool


SCENARIOS = {
    "chat": Scenario("Whole answers", "latency=300ms,tokens=100", 300, stream=False),
    "stream": Scenario("Streams of 50 chunks", "ttft=300ms,tokens=50,gap=10ms", 60, stream=True),
}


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


def configuration(provider: str) -> str:
    documents = [
        "apiVersion: tallygate.dev/v1alpha1\nkind: Provider\nmetadata: {name: fake}\n"
        f"spec: {{type: fake, baseUrl: '{provider}/v1'}}\n"
    ]
    for name, scenario in SCENARIOS.items():
        documents += [
            f"apiVersion: tallygate.dev/v1alpha1\nkind: Deployment\nmetadata: {{name: {name}}}\n"
            f"spec: {{provider: fake, upstreamModel: 'fake/{scenario.script}', "
            "capabilities: [chat], maxOutputTokens: 1000, "
            "pricing: {inputUsdPerMillion: 0, outputUsdPerMillion: 0}}\n",
            f"apiVersion: tallygate.dev/v1alpha1\nkind: Route\nmetadata: {{name: {name}}}\n"
            f"spec: {{targets: [{{deployment: {name}}}]}}\n",
        ]
    return "---\n".join(documents)


def serve_gateway(client: str, port: int, provider: str) -> None:
    def new_client() -> UpstreamClient:
        return AiohttpClient() if client == "aiohttp" else HttpcoreClient(allow_private=True)

    config = read_config(configuration(provider), SystemClock())
    dataplane = Dataplane(config, new_client, max_request_bytes=1024 * 1024).app()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] == "/cpu":
            await _send_cpu_seconds(send)
        else:
            await dataplane(scope, receive, send)

    _serve(app, port)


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


async def ask(session: aiohttp.ClientSession, url: str, body: bytes) -> float:
    """Milliseconds until the first chunk with a word, or until the whole answer."""
    start = time.perf_counter()
    first = None
    async with session.post(f"{url}/v1/chat/completions", data=body) as response:
        assert response.status == 200, await response.text()
        async for piece in response.content.iter_any():
            if first is None and b"quick" in piece:
                first = time.perf_counter()
    end = time.perf_counter()
    assert first is not None
    return ((first if b'"stream": true' in body else end) - start) * 1000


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
                tasks.append(asyncio.create_task(ask(session, url, body)))
            return await asyncio.gather(*tasks)

        await send_for(WARM_UP_SECONDS)
        before = await cpu_seconds()
        samples = sorted(await send_for(SECONDS))
        cpu = await cpu_seconds() - before
    count = len(samples)
    return Run(samples[count // 2], samples[count * 99 // 100], cpu * 1000 / count)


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
        what = "first word" if scenario.stream else "whole answer"
        print(f"    {what} p50".ljust(22), spread([r.p50 - d.p50 for r, d in pairs]))
        print(f"    {what} p99".ljust(22), spread([r.p99 - d.p99 for r, d in pairs]))
        print("    processor time".ljust(22), spread([run.cpu_ms for run in runs]))


def main() -> None:
    print(machine())
    port = free_port()
    provider = f"http://127.0.0.1:{port}"
    ports = {client: free_port() for client in CLIENTS}
    tallygate = Path(sys.executable).with_name("tallygate")

    def gateway(client: str) -> tuple[str | Path, ...]:
        return sys.executable, __file__, client, str(ports[client]), provider

    with (
        process(tallygate, "fake-provider", "--port", str(port), port=port),
        process(*gateway("httpcore2"), port=ports["httpcore2"]),
        process(*gateway("aiohttp"), port=ports["aiohttp"]),
    ):
        for name, scenario in SCENARIOS.items():
            direct: list[Run] = []
            through: dict[str, list[Run]] = {client: [] for client in CLIENTS}
            for number in range(ROUNDS):
                direct.append(uvloop.run(measure(provider, name, direct=True)))
                # The order changes too, in case the second one has it easier.
                for client in CLIENTS if number % 2 else reversed(CLIENTS):
                    url = f"http://127.0.0.1:{ports[client]}"
                    through[client].append(uvloop.run(measure(url, name, direct=False)))
            report(scenario, direct, through)
    print(f"\nload average at the end {os.getloadavg()[0]:.1f}")


if __name__ == "__main__":
    if sys.argv[1:]:
        serve_gateway(sys.argv[1], int(sys.argv[2]), sys.argv[3])
    else:
        main()
