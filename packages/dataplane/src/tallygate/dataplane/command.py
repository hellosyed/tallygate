"""`tallygate dataplane`"""

from __future__ import annotations

import logging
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
from tallygate.limits.limiter import Limiter
from tallygate.limits.redis_store import RedisStore, connect
from tallygate.providers.httpcore_client import HttpcoreClient
from tallygate.routing.health import Health

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from starlette.types import ASGIApp

    from tallygate.config.snapshot import Snapshot
    from tallygate.dataplane.runtime import Runtime

logger = logging.getLogger(__name__)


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


def build_gateway(settings: DataplaneSettings) -> tuple[ASGIApp, SnapshotSource]:
    """The gateway, and the source of its snapshots."""
    clock = SystemClock()

    def new_client() -> HttpcoreClient:
        return HttpcoreClient(
            allow_private=settings.allow_private_upstreams,
            max_connections=settings.max_connections,
        )

    try:
        secrets = InternalSecrets.load(settings.internal_secret)
        keyring = crypto.Keyring.load(settings.kek)
        pepper = tokens.Pepper.load(settings.pepper)
    except (SigningError, crypto.KeyringError, tokens.PepperError, UnreadableSecretError) as error:
        _fail(str(error))
    health = Health(settings.breaker_rules, settings.budget_rules, clock.monotonic)
    current = Current(new_client, clock, health=health)
    # Apart from the client that listens for changes, which waits on its connection.
    redis_url = None if settings.redis_url is None else settings.redis_url.get_secret_value()
    counting = None if redis_url is None else connect(redis_url)
    limiter = Limiter(
        None if counting is None else RedisStore(counting),
        clock,
        lease_grace=settings.lease_grace_seconds,
    )

    def build(snapshot: Snapshot) -> Runtime:
        if counting is None and (snapshot.config.rate_limits or snapshot.config.budgets):
            logger.warning("there are limits but no Redis: each gateway process counts by itself")
        return build_runtime(snapshot, keyring, clock)

    source = SnapshotSource(
        url=str(settings.control_plane_url),
        secrets=secrets,
        current=current,
        build=build,
        on_budgets=limiter.know_settled,
        path=settings.snapshot_file,
        poll_seconds=settings.poll_seconds,
    )

    @asynccontextmanager
    async def polling() -> AsyncIterator[None]:
        await source.load_from_disk()
        async with AsyncExitStack() as stack:
            if counting is not None:
                stack.push_async_callback(counting.aclose)
            # Every request has ended by now, but some may not be settled yet.
            stack.push_async_callback(limiter.aclose)
            client = None
            if redis_url is not None:
                client = Redis.from_url(redis_url, socket_connect_timeout=2)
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
        Authenticator(pepper, settings.trusted_proxies, clock),
        max_request_bytes=settings.max_request_bytes,
        limiter=limiter,
        lifespan=polling,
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
        # The gateway reads X-Forwarded-For itself, only from its trusted proxies.
        proxy_headers=False,
    )
