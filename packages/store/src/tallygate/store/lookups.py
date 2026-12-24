"""The reads that come before anyone knows the organisation (ADR 0016).

Each function here is the only user of one name in `tallygate.store.guard.LOOKUPS`. They
only read, and only by a value that is unique in the whole installation.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from tallygate.store import records, schema
from tallygate.store.guard import LOOKUP_OPTION

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy import RowMapping, Select
    from sqlalchemy.ext.asyncio import AsyncConnection


async def _one(
    connection: AsyncConnection, statement: Select[tuple[object, ...]], lookup: str
) -> RowMapping | None:
    result = await connection.execute(statement, execution_options={LOOKUP_OPTION: lookup})
    return result.mappings().one_or_none()


async def user_by_email(
    connection: AsyncConnection, email: str
) -> tuple[UUID, records.User] | None:
    """The user's organisation and the user, to sign in. `email` in any case."""
    table = schema.users
    statement = select(table).where(table.c.email == email.lower())
    row = await _one(connection, statement, "user by email")
    return None if row is None else (records.org_of(row), records.User.from_row(row))


async def api_key_by_prefix(
    connection: AsyncConnection, prefix: str
) -> tuple[UUID, records.ApiKey] | None:
    """The key's organisation and the key, to check a gateway key."""
    table = schema.api_keys
    statement = select(table).where(table.c.prefix == prefix)
    row = await _one(connection, statement, "api key by prefix")
    return None if row is None else (records.org_of(row), records.ApiKey.from_row(row))


async def admin_token_by_prefix(
    connection: AsyncConnection, prefix: str
) -> tuple[UUID, records.AdminToken] | None:
    """The token's organisation and the token, to check an admin token."""
    table = schema.admin_tokens
    statement = select(table).where(table.c.prefix == prefix)
    row = await _one(connection, statement, "admin token by prefix")
    if row is None:
        return None
    return records.org_of(row), records.AdminToken.from_row(row)


async def session_by_id(
    connection: AsyncConnection, session_id: UUID
) -> tuple[UUID, records.Session] | None:
    """The session's organisation and the session, to check a cookie."""
    table = schema.sessions
    statement = select(table).where(table.c.id == session_id)
    row = await _one(connection, statement, "session by id")
    return None if row is None else (records.org_of(row), records.Session.from_row(row))
