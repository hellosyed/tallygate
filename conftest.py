"""Settings shared by every test."""

from __future__ import annotations

import pytest


@pytest.fixture
def anyio_backend() -> str:
    """The services run on asyncio only."""
    return "asyncio"
