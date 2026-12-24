"""A pytest fixture for Redis: one container for the whole run, from the image compose pins.

The root `conftest.py` loads this module, so that every package shares the one container.
"""

from __future__ import annotations

import re
import socket
import time
from typing import TYPE_CHECKING

import pytest
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import ExecWaitStrategy

from tallygate.testing.postgres import COMPOSE_FILE

if TYPE_CHECKING:
    from collections.abc import Iterator


def pinned_redis() -> str:
    images = re.findall(r"^ *image: (redis:\S+)$", COMPOSE_FILE.read_text(), re.MULTILINE)
    if len(images) != 1:
        raise LookupError(f"expected one Redis image in {COMPOSE_FILE}, found {images}")
    return str(images[0])


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
    container = (
        DockerContainer(pinned_redis())
        .with_command("redis-server --save '' --appendonly no --maxmemory 32mb")
        .with_exposed_ports(6379)
        .waiting_for(ExecWaitStrategy(["redis-cli", "ping"]).with_startup_timeout(60))
    )
    with container:
        host = container.get_container_host_ip()
        port = int(container.get_exposed_port(6379))
        _wait_until_reachable(host, port)
        yield f"redis://{host}:{port}/0"


def _wait_until_reachable(host: str, port: int, seconds: float = 30) -> None:
    """The server can be ready before Docker forwards its port, notably with colima."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            with socket.create_connection((host, port), timeout=1) as connection:
                connection.sendall(b"PING\r\n")
                if connection.recv(16).startswith(b"+PONG"):
                    return
        except OSError:
            pass
        if time.monotonic() > deadline:
            raise TimeoutError(f"Redis at {host}:{port} is not reachable")
        time.sleep(0.2)
