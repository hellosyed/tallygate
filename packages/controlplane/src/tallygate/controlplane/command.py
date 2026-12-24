"""`tallygate controlplane`, `tallygate migrate` and `tallygate bootstrap`.

Settings come from `TALLYGATE_CONTROLPLANE_*` environment variables, as for the server.
"""

from __future__ import annotations

import re
import secrets
import sys
from typing import TYPE_CHECKING, NoReturn

import anyio
import anyio.to_thread
import uvicorn
from argon2 import PasswordHasher
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from tallygate.config import crypto, tokens
from tallygate.config.types import UnreadableSecretError
from tallygate.controlplane.app import create_app
from tallygate.controlplane.context import Services
from tallygate.controlplane.settings import ControlplaneSettings
from tallygate.core.clock import SystemClock
from tallygate.core.ids import IdGenerator
from tallygate.store import migrate as migrations
from tallygate.store import records
from tallygate.store.database import connect, connect_for_migrations
from tallygate.store.repositories import OrgScope

if TYPE_CHECKING:
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncEngine

PASSWORD_BYTES = 18
"""A printed password of 24 characters."""
UNIQUE_VIOLATION = "23505"
EMAIL = re.compile(r"(?=.{3,320}$)[^@\s]+@[^@\s]+")
SLUG = re.compile(r"(?=.{1,63}$)[a-z0-9]([-a-z0-9]*[a-z0-9])?")


def _fail(message: str) -> NoReturn:
    sys.stderr.write(f"{message}\n")
    sys.exit(2)


def _settings() -> ControlplaneSettings:
    try:
        return ControlplaneSettings()
    except ValidationError as error:
        for problem in error.errors(include_url=False):
            name = "_".join(map(str, problem["loc"])).upper()
            sys.stderr.write(f"TALLYGATE_CONTROLPLANE_{name}: {problem['msg']}\n")
        sys.exit(2)


def _engine(settings: ControlplaneSettings) -> AsyncEngine:
    return connect(settings.database_url.get_secret_value())


def build_app(settings: ControlplaneSettings, engine: AsyncEngine) -> FastAPI:
    """The admin API, with its secrets read from where the settings say."""
    try:
        pepper = tokens.Pepper.load(settings.pepper)
        keyring = crypto.Keyring.load(settings.kek)
    except (tokens.PepperError, crypto.KeyringError, UnreadableSecretError) as error:
        _fail(str(error))
    services = Services(transaction=engine.begin, pepper=pepper, keyring=keyring, settings=settings)
    return create_app(services)


def controlplane() -> None:
    """Serve the admin API. Run `tallygate migrate` first."""
    settings = _settings()
    app = build_app(settings, _engine(settings))
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        access_log=False,
        server_header=False,
        proxy_headers=False,
    )


def migrate() -> None:
    """Bring the database schema up to date. Safe to run again."""
    settings = _settings()

    async def run() -> None:
        engine = connect_for_migrations(settings.database_url.get_secret_value())
        try:
            await migrations.upgrade(engine)
        finally:
            await engine.dispose()

    anyio.run(run)
    sys.stdout.write("The database schema is up to date.\n")


async def create_first_admin(
    engine: AsyncEngine,
    *,
    email: str,
    name: str,
    organization: str,
    slug: str,
    passwords: PasswordHasher,
) -> str:
    """Create the organisation and its first admin, and return the admin's password.

    Raises `FileExistsError` when the organisation exists already: there is one per
    installation, and the database refuses a second.
    """
    ids = IdGenerator(SystemClock())
    password = secrets.token_urlsafe(PASSWORD_BYTES)
    password_hash = await anyio.to_thread.run_sync(passwords.hash, password)
    org_id = ids.new()
    try:
        async with engine.begin() as connection:
            scope = OrgScope(connection, org_id)
            await scope.organization.add(
                records.Organization(id=org_id, name=organization, slug=slug)
            )
            admin = await scope.users.add(
                records.User(
                    id=ids.new(),
                    email=email.lower(),
                    name=name,
                    password_hash=password_hash,
                    is_org_admin=True,
                )
            )
            await scope.audit_log.add(
                records.AuditEvent(
                    id=ids.new(),
                    actor_type="system",
                    action="bootstrap",
                    target_type="user",
                    target_id=str(admin.id),
                    after={"email": admin.email, "orgAdmin": True},
                )
            )
    except IntegrityError as error:
        if getattr(error.orig, "sqlstate", None) != UNIQUE_VIOLATION:
            raise
        raise FileExistsError("the organisation exists already") from error
    return password


def bootstrap(
    email: str, name: str = "Admin", organization: str = "TallyGate", slug: str = "default"
) -> None:
    """Create the organisation and its first admin, once, and print the admin's password.

    The password is shown only here. Sign in with it and set your own with
    `POST /admin/v1/auth/password`.
    """
    if not EMAIL.fullmatch(email):
        _fail(f"{email!r} is not an email address.")
    if not SLUG.fullmatch(slug):
        _fail("The slug can have lower-case letters, digits and dashes.")
    settings = _settings()

    async def run() -> str:
        engine = _engine(settings)
        try:
            return await create_first_admin(
                engine,
                email=email,
                name=name,
                organization=organization,
                slug=slug,
                passwords=PasswordHasher(),
            )
        finally:
            await engine.dispose()

    try:
        password = anyio.run(run)
    except FileExistsError:
        _fail("TallyGate has an organisation already, so bootstrap has nothing to do.")
    sys.stdout.write(
        f"Created the organisation {organization!r} and its admin {email.lower()}.\n"
        f"Password, shown only now: {password}\n"
    )
