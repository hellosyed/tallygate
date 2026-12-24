"""`tallygate controlplane`, `tallygate migrate` and `tallygate bootstrap`.

Settings come from `TALLYGATE_CONTROLPLANE_*` environment variables, as for the server.
"""

from __future__ import annotations

import asyncio
import re
import secrets
import signal
import sys
from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING, NoReturn, override

import anyio
import anyio.to_thread
import uvicorn
from argon2 import PasswordHasher
from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy.exc import IntegrityError

from tallygate.config import crypto, tokens
from tallygate.config.signing import InternalSecrets, SigningError
from tallygate.config.types import UnreadableSecretError
from tallygate.controlplane.announce import TIMEOUT_SECONDS, RedisAnnouncer, nobody
from tallygate.controlplane.app import create_app
from tallygate.controlplane.context import Services
from tallygate.controlplane.files import watch_files
from tallygate.controlplane.internal import InternalServices, create_internal_app
from tallygate.controlplane.settings import ControlplaneSettings
from tallygate.core.clock import SystemClock
from tallygate.core.ids import IdGenerator
from tallygate.store import migrate as migrations
from tallygate.store import records
from tallygate.store.database import connect, connect_for_migrations
from tallygate.store.repositories import OrgScope

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncEngine
    from starlette.applications import Starlette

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


def build_services(
    settings: ControlplaneSettings,
    engine: AsyncEngine,
    announce: Callable[[], Awaitable[None]] = nobody,
) -> Services:
    """What the admin API and the config files' loader need, with the secrets read from where
    the settings say."""
    try:
        pepper = tokens.Pepper.load(settings.pepper)
        keyring = crypto.Keyring.load(settings.kek)
    except (tokens.PepperError, crypto.KeyringError, UnreadableSecretError) as error:
        _fail(str(error))
    return Services(
        transaction=engine.begin,
        pepper=pepper,
        keyring=keyring,
        settings=settings,
        announce=announce,
    )


def build_app(
    settings: ControlplaneSettings,
    engine: AsyncEngine,
    announce: Callable[[], Awaitable[None]] = nobody,
) -> FastAPI:
    """The admin API, with its secrets read from where the settings say."""
    return create_app(build_services(settings, engine, announce))


def build_internal_app(settings: ControlplaneSettings, engine: AsyncEngine) -> Starlette:
    """The internal API that gateways fetch snapshots from."""
    try:
        internal_secrets = InternalSecrets.load(settings.internal_secret)
    except SigningError as error:
        _fail(str(error))
    consistent = engine.execution_options(
        isolation_level="REPEATABLE READ", postgresql_readonly=True
    )
    return create_internal_app(
        InternalServices(read=consistent.begin, write=engine.begin, secrets=internal_secrets)
    )


class _Server(uvicorn.Server):
    """Leaves signals to `serve_together`, which stops both servers on the first one."""

    @override
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


def _server(app: FastAPI | Starlette, host: str, port: int) -> uvicorn.Server:
    config = uvicorn.Config(
        app, host=host, port=port, access_log=False, server_header=False, proxy_headers=False
    )
    return _Server(config)


async def serve_together(*servers: uvicorn.Server) -> None:
    loop = asyncio.get_running_loop()

    def stop() -> None:
        for server in servers:
            server.should_exit = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop)
    try:
        async with anyio.create_task_group() as group:
            for server in servers:
                group.start_soon(server.serve)
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)


def controlplane() -> None:
    """Serve the admin API and the internal API. Run `tallygate migrate` first."""
    settings = _settings()
    engine = _engine(settings)
    client = None
    if settings.redis_url is not None:
        client = Redis.from_url(
            settings.redis_url.get_secret_value(),
            socket_connect_timeout=TIMEOUT_SECONDS,
            socket_timeout=TIMEOUT_SECONDS,
        )
    announce = nobody if client is None else RedisAnnouncer(client)
    services = build_services(settings, engine, announce)
    admin = _server(create_app(services), settings.host, settings.port)
    internal = _server(
        build_internal_app(settings, engine), settings.internal_host, settings.internal_port
    )

    async def run() -> None:
        try:
            async with anyio.create_task_group() as group:
                if settings.config_dir is not None:
                    group.start_soon(
                        partial(
                            watch_files,
                            services,
                            settings.config_dir,
                            prune=settings.config_prune,
                            every_seconds=settings.config_poll_seconds,
                        )
                    )
                await serve_together(admin, internal)
                group.cancel_scope.cancel()
        finally:
            if client is not None:
                await client.aclose()

    asyncio.run(run())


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
