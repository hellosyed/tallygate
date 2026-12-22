"""The engine that every service uses to reach Postgres."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import create_async_engine

from tallygate.store import guard

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine


def connect(url: str) -> AsyncEngine:
    """An engine for `postgresql+asyncpg://...` that checks every statement (ADR 0016).

    Migrations use an engine of their own, without the check: they change tables, not rows.
    """
    if not url.startswith("postgresql+asyncpg://"):
        raise ValueError("the store needs a postgresql+asyncpg:// URL")
    engine = create_async_engine(url)
    guard.install(engine)
    return engine
