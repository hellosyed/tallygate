"""What every request handler gets: the services, a transaction, and who is calling.

Each request runs in one transaction, which commits when the handler returns and is undone
when it raises.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Final, Literal
from uuid import UUID

from argon2 import PasswordHasher
from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncConnection

from tallygate.config import tokens
from tallygate.controlplane.announce import changed_config, nobody
from tallygate.controlplane.errors import ApiError
from tallygate.core.addresses import Resolver, resolve
from tallygate.core.clock import SystemClock
from tallygate.core.ids import IdGenerator
from tallygate.store import lookups
from tallygate.store.repositories import OrgScope

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
    from contextlib import AbstractAsyncContextManager

    from tallygate.config.crypto import Keyring
    from tallygate.controlplane.settings import ControlplaneSettings

SESSION_COOKIE: Final = "tallygate_session"
CSRF_HEADER: Final = "x-tallygate-csrf"
SAFE_METHODS: Final = frozenset({"GET", "HEAD", "OPTIONS"})

type Transaction = Callable[[], AbstractAsyncContextManager[AsyncConnection]]


@dataclass(frozen=True)
class Services:
    """What the application needs from outside. Tests give it their own transactions."""

    transaction: Transaction
    pepper: tokens.Pepper = field(repr=False)
    keyring: Keyring = field(repr=False)
    settings: ControlplaneSettings
    passwords: PasswordHasher = field(default_factory=PasswordHasher)
    ids: IdGenerator = field(default_factory=lambda: IdGenerator(SystemClock()))
    resolver: Resolver = resolve
    """Looks up provider host names when they are saved."""
    announce: Callable[[], Awaitable[None]] = nobody
    """Tells gateways that the config changed. Called after the change is committed."""


def services(request: Request) -> Services:
    found = request.app.state.services
    if not isinstance(found, Services):
        raise TypeError("the app was made without its services")
    return found


ServicesDep = Annotated[Services, Depends(services)]


async def connection(request: Request, found: ServicesDep) -> AsyncIterator[AsyncConnection]:
    async with found.transaction() as opened:
        yield opened
    # Only once it is committed, or a gateway could poll before the change is there to see.
    if changed_config(request):
        await found.announce()


Connection = Annotated[AsyncConnection, Depends(connection, scope="function")]


@dataclass(frozen=True)
class Principal:
    """Who is calling: a person with a session, or an admin token."""

    org: UUID
    actor_type: Literal["user", "admin_token"]
    actor_id: UUID
    org_admin: bool
    teams: Mapping[UUID, str]
    """Team ids and the role in each."""
    session_id: UUID | None = None

    def role_in(self, team: UUID) -> str | None:
        return self.teams.get(team)


def unauthenticated() -> ApiError:
    return ApiError(401, "unauthenticated", "sign in, or send an admin token")


def csrf_token(pepper: tokens.Pepper, session_secret: str) -> str:
    """The CSRF token of a session, derived from its secret, so `/auth/me` can return it."""
    return pepper.digest("csrf", f"token for {session_secret}").hex()


async def _from_token(opened: AsyncConnection, found: Services, header: str) -> Principal | None:
    scheme, _, text = header.partition(" ")
    parts = tokens.parse("admin token", text.strip()) if scheme.lower() == "bearer" else None
    if parts is None:
        return None
    prefix, secret = parts
    row = await lookups.admin_token_by_prefix(opened, prefix)
    if row is None:
        return None
    org, token = row
    now = datetime.now(UTC)
    if (
        not found.pepper.matches("admin token", secret, token.secret_hmac)
        or token.revoked_at is not None
        or (token.expires_at is not None and token.expires_at <= now)
    ):
        return None
    teams = {} if token.team_id is None else {token.team_id: token.role}
    return Principal(org, "admin_token", token.id, token.role == "org_admin", teams)


async def _from_session(
    opened: AsyncConnection, found: Services, cookie: str, request: Request
) -> Principal | None:
    text, _, secret = cookie.partition(".")
    try:
        session_id = UUID(text)
    except ValueError:
        return None
    row = await lookups.session_by_id(opened, session_id)
    if row is None:
        return None
    org, session = row
    if not found.pepper.matches("session", secret, session.secret_hmac):
        return None
    scope = OrgScope(opened, org)
    if await scope.sessions.seen(session.id, idle=found.settings.session_idle) is None:
        return None
    user = await scope.users.get(session.user_id)
    if user is None or user.disabled_at is not None:
        return None
    if request.method not in SAFE_METHODS:
        sent = request.headers.get(CSRF_HEADER, "")
        if not found.pepper.matches("csrf", sent, session.csrf_hmac):
            raise ApiError(403, "csrf", f"changes need the {CSRF_HEADER} header from sign-in")
    teams = {m.team_id: m.role for m in await scope.memberships.list(user_id=user.id)}
    return Principal(org, "user", user.id, user.is_org_admin, teams, session.id)


async def principal(request: Request, opened: Connection, found: ServicesDep) -> Principal:
    """The caller, or a 401 answer."""
    header = request.headers.get("authorization")
    if header is not None:
        caller = await _from_token(opened, found, header)
    else:
        cookie = request.cookies.get(SESSION_COOKIE)
        caller = None if cookie is None else await _from_session(opened, found, cookie, request)
    if caller is None:
        raise unauthenticated()
    return caller


Caller = Annotated[Principal, Depends(principal)]
