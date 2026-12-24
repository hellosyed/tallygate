"""Running `tallygate` commands as an operator would, for tests of whole processes."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import httpx2

from tallygate.testing.server import eventually

if TYPE_CHECKING:
    from collections.abc import Iterator

TALLYGATE = Path(sys.executable).with_name("tallygate")


def free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port: int = listener.getsockname()[1]
        return port


def run_tallygate(*arguments: str, **settings: str) -> str:
    """Run a `tallygate` command to its end, and return what it printed."""
    done = subprocess.run(  # noqa: S603  # Our own command.
        [TALLYGATE, *arguments],
        env={**os.environ, **settings},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if done.returncode != 0:
        raise AssertionError(done.stdout + done.stderr)
    return done.stdout


@contextmanager
def tallygate(*arguments: str, ready: str, **settings: str) -> Iterator[None]:
    """Run a `tallygate` command until the end of the block."""
    process = subprocess.Popen(  # noqa: S603  # Our own command.
        [TALLYGATE, *arguments],
        env={**os.environ, **settings},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    def is_ready() -> bool:
        if process.poll() is not None:
            raise AssertionError(process.communicate()[0])
        try:
            return httpx2.get(ready, trust_env=False).is_success
        except httpx2.TransportError:
            return False

    try:
        eventually(is_ready)
        yield
    finally:
        process.terminate()
        output, _ = process.communicate(timeout=10)
        # Shown by pytest when a test fails.
        sys.stdout.write(output)
