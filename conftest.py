"""Settings shared by every test."""

from __future__ import annotations

import pytest

pytest_plugins = ["tallygate.testing.postgres", "tallygate.testing.redis"]


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    """The services run on asyncio only, which asyncpg needs too. One loop for the whole
    session, so that session fixtures such as the Postgres container can be async."""
    return "asyncio"
