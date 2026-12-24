"""`tallygate dataplane`"""

from __future__ import annotations

import sys
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, NoReturn

import anyio
import uvicorn
from pydantic import ValidationError
from redis.asyncio import Redis

from tallygate.config import crypto, tokens
from tallygate.config.signing import InternalSecrets, SigningError
from tallygate.config.types import UnreadableSecretError
from tallygate.core.clock import SystemClock
from tallygate.dataplane.app import Dataplane
from tallygate.dataplane.auth import Authenticator
from tallygate.dataplane.runtime import Current, build_runtime
from tallygate.dataplane.settings import DataplaneSettings
from tallygate.dataplane.snapshots import SnapshotSource, listen_for_changes
from tallygate.dataplane.static_config import ConfigError, load_config
from tallygate.providers.httpcore_client import HttpcoreClient

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from starlette.types import ASGIApp


def _fail(message: str) -> NoReturn:
    sys.stderr.write(f"{message}\n")
    sys.exit(2)


def _settings() -> DataplaneSettings:
    try:
        return DataplaneSettings()
    except ValidationError as error:
        for problem in error.errors(include_url=False):
            name = "_".join(map(str, problem["loc"])).upper() or "SETTINGS"
            sys.stderr.write(f"TALLYGATE_DATAPLANE_{name}: {problem['msg']}\n")
        sys.exit(2)


def build_gateway(settings: DataplaneSettings) -> tuple[ASGIApp, SnapshotSource | None]:
    """The gateway, and the source of its snapshots unless it serves a YAML file."""
    clock = SystemClock()

    def new_client() -> HttpcoreClient:
        return HttpcoreClient(
            allow_private=settings.allow_private_upstreams,
            max_connections=settings.max_connections,
        )

    if settings.config_file is not None:
        try:
            config = load_config(settings.config_file, clock)
        except ConfigError as error:
            _fail(str(error))
        current = Current(new_client, clock, config.runtime())
        return Dataplane(current, max_request_bytes=settings.max_request_bytes).app(), None

    try:
        secrets = InternalSecrets.load(settings.internal_secret)
        keyring = crypto.Keyring.load(settings.kek)
        pepper = tokens.Pepper.load(settings.pepper)
    except (SigningError, crypto.KeyringError, tokens.PepperError, UnreadableSecretError) as error:
        _fail(str(error))
    current = Current(new_client, clock)
    source = SnapshotSource(
        url=str(settings.control_plane_url),
        secrets=secrets,
        current=current,
        build=lambda snapshot: build_runtime(snapshot, keyring, clock),
        path=settings.snapshot_file,
        poll_seconds=settings.poll_seconds,
    )

    @asynccontextmanager
    async def polling() -> AsyncIterator[None]:
        await source.load_from_disk()
        async with AsyncExitStack() as stack:
            client = None
            if settings.redis_url is not None:
                client = Redis.from_url(
                    settings.redis_url.get_secret_value(), socket_connect_timeout=2
                )
                # Closed last, after the tasks that use it have stopped.
                stack.push_async_callback(client.aclose)
            group = await stack.enter_async_context(anyio.create_task_group())
            group.start_soon(source.run)
            if client is not None:
                group.start_soon(listen_for_changes, client, source)
            yield
            group.cancel_scope.cancel()

    app = Dataplane(
        current,
        max_request_bytes=settings.max_request_bytes,
        lifespan=polling,
        authenticator=Authenticator(pepper, settings.trusted_proxies, clock),
    )
    return app.app(), source


def dataplane() -> None:
    """Serve the OpenAI API. Settings come from TALLYGATE_DATAPLANE_* environment variables."""
    settings = _settings()
    app, _ = build_gateway(settings)
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        loop="uvloop",
        http="httptools",
        access_log=False,
        server_header=False,
        # Forwarded headers are only for logs, which do not exist yet, so nobody is trusted.
        proxy_headers=False,
    )
