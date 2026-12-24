"""The admin API against real Postgres, behind the organisation guard.

Each test has one connection with a transaction that is rolled back at the end. Each request
runs in a savepoint inside it, so a request that fails undoes only its own changes, as it would
in production.
"""

from __future__ import annotations

import base64
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import httpx2
import pytest
from argon2 import PasswordHasher

from tallygate.config import tokens
from tallygate.config.crypto import Keyring, generate_key
from tallygate.config.tokens import Pepper, generate_pepper
from tallygate.controlplane.app import create_app
from tallygate.controlplane.context import CSRF_HEADER, Services
from tallygate.controlplane.settings import ControlplaneSettings
from tallygate.store import records
from tallygate.store.database import connect
from tallygate.store.repositories import OrgScope

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from datetime import datetime
    from uuid import UUID

    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

BASE_URL = "https://testserver"
"""HTTPS, because the session cookie is only sent over it."""

FAST_PASSWORDS = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
"""Argon2id at its cheapest. Production uses the library's defaults."""


@pytest.fixture
async def connection(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    guarded = connect(engine.url.render_as_string(hide_password=False))
    async with guarded.connect() as opened:
        outer = await opened.begin()
        yield opened
        await outer.rollback()
    await guarded.dispose()


def settings(**changes: object) -> ControlplaneSettings:
    values: dict[str, object] = {"database_url": "postgresql+asyncpg://unused/unused"}
    return ControlplaneSettings.model_validate(values | changes)


async def no_lookups(host: str, port: int) -> list[str]:
    """Tests never ask real DNS. Names that do not resolve are saved, as the gateway checks them."""
    raise OSError(f"no lookups in tests: {host}:{port}")


@pytest.fixture
def services(connection: AsyncConnection) -> Services:
    @asynccontextmanager
    async def savepoint() -> AsyncIterator[AsyncConnection]:
        async with connection.begin_nested():
            yield connection

    return Services(
        transaction=savepoint,
        pepper=Pepper.parse(generate_pepper()),
        keyring=Keyring.parse(generate_key()),
        settings=settings(),
        passwords=FAST_PASSWORDS,
        resolver=no_lookups,
    )


@pytest.fixture
def app(services: Services) -> FastAPI:
    return create_app(services)


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx2.AsyncClient]:
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url=BASE_URL
    ) as opened:
        yield opened


@dataclass
class World:
    """An organisation with an admin and one team, made fresh for each test."""

    org: records.Organization
    admin: records.User
    password: str = field(repr=False)
    team: records.Team


@dataclass
class Seed:
    """Adds rows straight to the store, as setup for a test."""

    connection: AsyncConnection
    services: Services

    def scope(self, org: UUID) -> OrgScope:
        return OrgScope(self.connection, org)

    async def user(
        self, org: UUID, email: str, *, password: str | None = None, org_admin: bool = False
    ) -> records.User:
        password_hash = None if password is None else self.services.passwords.hash(password)
        return await self.scope(org).users.add(
            records.User(
                id=self.services.ids.new(),
                email=email,
                name=email.split("@", maxsplit=1)[0].title(),
                password_hash=password_hash,
                is_org_admin=org_admin,
            )
        )

    async def token(
        self,
        org: UUID,
        *,
        role: str = "org_admin",
        team_id: UUID | None = None,
        revoked_at: datetime | None = None,
        expires_at: datetime | None = None,
    ) -> tuple[tokens.Issued, records.AdminToken]:
        issued = tokens.issue("admin token")
        token = records.AdminToken(
            id=self.services.ids.new(),
            name="ci",
            prefix=issued.prefix,
            secret_hmac=self.services.pepper.digest("admin token", issued.secret),
            role=role,
            team_id=team_id,
            revoked_at=revoked_at,
            expires_at=expires_at,
        )
        return issued, await self.scope(org).admin_tokens.add(token)


@pytest.fixture
def seed(connection: AsyncConnection, services: Services) -> Seed:
    return Seed(connection, services)


@pytest.fixture
async def world(seed: Seed) -> World:
    org_id = seed.services.ids.new()
    scope = seed.scope(org_id)
    org = await scope.organization.add(records.Organization(id=org_id, name="Acme", slug="acme"))
    password = secrets.token_urlsafe(16)
    admin = await seed.user(org_id, "admin@acme.example", password=password, org_admin=True)
    team = await scope.teams.add(records.Team(id=seed.services.ids.new(), name="search"))
    return World(org=org, admin=admin, password=password, team=team)


class Recorder:
    """Every answer the client got, as text: status line, headers and body."""

    def __init__(self) -> None:
        self.answers: list[str] = []

    async def __call__(self, response: httpx2.Response) -> None:
        await response.aread()
        headers = "\n".join(f"{name}: {value}" for name, value in response.headers.items())
        self.answers.append(f"{response.status_code}\n{headers}\n{response.text}")

    def count(self, secret: str) -> int:
        return sum(answer.count(secret) for answer in self.answers)


@pytest.fixture
def recorder() -> Recorder:
    return Recorder()


@pytest.fixture
async def recorded(app: FastAPI, recorder: Recorder) -> AsyncIterator[httpx2.AsyncClient]:
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url=BASE_URL,
        event_hooks={"response": [recorder]},
    ) as opened:
        yield opened


@pytest.fixture
async def signed_in_admin(recorded: httpx2.AsyncClient, world: World) -> dict[str, str]:
    """Headers that send the org admin's session, through the recording client."""
    answer = await recorded.post(
        "/admin/v1/auth/login", json={"email": world.admin.email, "password": world.password}
    )
    cookie = answer.headers["set-cookie"].split(";")[0]
    recorded.cookies.clear()
    return {"cookie": cookie, CSRF_HEADER: answer.json()["csrfToken"]}


def encodings(material: bytes) -> list[str]:
    """Ways a secret or its ciphertext could be written into text."""
    return [
        material.hex(),
        base64.b64encode(material).decode(),
        base64.urlsafe_b64encode(material).decode().rstrip("="),
        repr(material)[2:-1],
    ]
