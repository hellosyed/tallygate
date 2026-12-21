"""Runs an ASGI app on a real socket, because disconnects and timeouts need one."""

from __future__ import annotations

import socket
import time
from contextlib import contextmanager
from threading import Thread
from typing import TYPE_CHECKING

import uvicorn

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from starlette.types import ASGIApp, Receive, Scope, Send

_PATIENCE = 10.0


class Slot:
    """An app that passes everything to another one, which can be replaced between tests.

    Starting and stopping a server takes much longer than most tests.
    """

    def __init__(self) -> None:
        self.app: ASGIApp | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self.app is not None:
            await self.app(scope, receive, send)


@contextmanager
def running(app: ASGIApp, certificate: Path | None = None) -> Iterator[str]:
    """Serve an app from another thread, on a free port. Gives its URL.

    With a PEM file that holds a key and a certificate, it uses TLS.
    """
    listener = socket.create_server(("127.0.0.1", 0))
    port: int = listener.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            lifespan="auto",
            log_level="critical",
            access_log=False,
            timeout_graceful_shutdown=1,
            ssl_certfile=certificate,
        )
    )
    thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        eventually(lambda: server.started or not thread.is_alive())
        if not thread.is_alive():
            raise RuntimeError("the server did not start")
        yield f"{'https' if certificate else 'http'}://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(_PATIENCE)
        listener.close()


def eventually(condition: Callable[[], object]) -> None:
    """Wait for something that another thread or process is about to do."""
    deadline = time.monotonic() + _PATIENCE
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("it did not happen in time")
        time.sleep(0.005)
