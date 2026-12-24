"""Pytest fixtures for Postgres: one container for the whole run, a new database per test.

The container runs the image that the compose stack pins. Each test gets a database copied
from a migrated template, which takes milliseconds instead of a full migration. The root
`conftest.py` loads this module, so that every package shares the one container.
"""

from __future__ import annotations

import asyncio
import re
import secrets
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import ExecWaitStrategy

from tallygate.store.migrate import upgrade

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from sqlalchemy.ext.asyncio import AsyncEngine

COMPOSE_FILE = Path(__file__).parents[5] / "deploy/compose/docker-compose.yml"
TEMPLATE = "migrated"


def pinned_postgres() -> str:
    images = re.findall(r"^ *image: (postgres:\S+)$", COMPOSE_FILE.read_text(), re.MULTILINE)
    if len(images) != 1:
        raise LookupError(f"expected one Postgres image in {COMPOSE_FILE}, found {images}")
    return str(images[0])


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    """The server's address, without a database."""
    with postgres_server() as url:
        yield url


@contextmanager
def postgres_server() -> Iterator[str]:
    """A Postgres server of its own, for a test that stops it. Its address, without a database."""
    password = secrets.token_hex(16)
    container = (
        DockerContainer(pinned_postgres())
        .with_env("POSTGRES_PASSWORD", password)
        .with_exposed_ports(5432)
        # Until initialisation is over, the server listens only on its Unix socket.
        .waiting_for(
            ExecWaitStrategy(
                ["pg_isready", "-h", "127.0.0.1", "-U", "postgres"]
            ).with_startup_timeout(90)
        )
    )
    with container:
        host = container.get_container_host_ip()
        port = container.get_exposed_port(5432)
        yield f"postgresql+asyncpg://postgres:{password}@{host}:{port}"


class Databases:
    """Creates databases on the test server."""

    def __init__(self, server: str) -> None:
        self._server = server
        self._admin = create_async_engine(
            f"{server}/postgres", poolclass=NullPool, isolation_level="AUTOCOMMIT"
        )

    async def wait_until_reachable(self, seconds: float = 30) -> None:
        """The server can be ready before Docker forwards its port, notably with colima."""
        deadline = time.monotonic() + seconds
        while True:
            try:
                async with self._admin.connect():
                    return
            except OSError:
                if time.monotonic() > deadline:
                    raise
                await asyncio.sleep(0.2)

    async def create(self, *, template: str | None = None) -> AsyncEngine:
        name = f"test_{secrets.token_hex(6)}"
        copy = "" if template is None else f" TEMPLATE {template}"
        async with self._admin.connect() as connection:
            await connection.execute(text(f"CREATE DATABASE {name}{copy}"))
        return create_async_engine(f"{self._server}/{name}", poolclass=NullPool)

    async def create_template(self) -> None:
        engine = await self.create()
        await upgrade(engine)
        await engine.dispose()
        async with self._admin.connect() as connection:
            await connection.execute(
                text(f"ALTER DATABASE {engine.url.database} RENAME TO {TEMPLATE}")
            )

    async def dispose(self) -> None:
        await self._admin.dispose()


@pytest.fixture(scope="session")
async def databases(postgres_url: str) -> AsyncIterator[Databases]:
    created = Databases(postgres_url)
    await created.wait_until_reachable()
    await created.create_template()
    yield created
    await created.dispose()


@pytest.fixture
async def engine(databases: Databases) -> AsyncIterator[AsyncEngine]:
    """A database with every migration applied."""
    created = await databases.create(template=TEMPLATE)
    yield created
    await created.dispose()


@pytest.fixture
async def empty_engine(databases: Databases) -> AsyncIterator[AsyncEngine]:
    created = await databases.create()
    yield created
    await created.dispose()
