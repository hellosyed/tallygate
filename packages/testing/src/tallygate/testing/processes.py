"""Running `tallygate` commands as an operator would, for tests of whole processes."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import httpx2

from tallygate.testing.server import eventually

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tallygate.testing.snapshots import Secrets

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
def tallygate(*arguments: str, ready: str, **settings: str) -> Iterator[subprocess.Popen[str]]:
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
        yield process
    finally:
        process.terminate()
        output, _ = process.communicate(timeout=10)
        # Shown by pytest when a test fails.
        sys.stdout.write(output)


@contextmanager
def fake_provider() -> Iterator[str]:
    """Gives the URL of a fake provider."""
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    with tallygate("fake-provider", "--port", str(port), ready=f"{url}/v1/models"):
        yield url


@dataclass(frozen=True)
class RunningGateway:
    url: str
    process: subprocess.Popen[str]


@contextmanager
def gateway(snapshot: Path, secrets: Secrets, **settings: str) -> Iterator[RunningGateway]:
    """A gateway that serves a snapshot it kept, as it does while the control plane is down.

    The settings are named without `TALLYGATE_DATAPLANE_`.
    """
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    chosen = {
        "CONTROL_PLANE_URL": f"http://127.0.0.1:{free_port()}",
        "SNAPSHOT_FILE": str(snapshot),
        "POLL_SECONDS": "300",
        "PORT": str(port),
        "ALLOW_PRIVATE_UPSTREAMS": "true",
        **settings,
    }
    environment = {f"TALLYGATE_DATAPLANE_{name}": value for name, value in chosen.items()}
    with tallygate(
        "dataplane", ready=f"{url}/readyz", **environment, **secrets.environment
    ) as process:
        yield RunningGateway(url, process)
