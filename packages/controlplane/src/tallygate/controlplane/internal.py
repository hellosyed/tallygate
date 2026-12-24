"""The internal API that gateways fetch snapshots from, on its own port (ADR 0021).

It is not part of the admin API: no OpenAPI description, no client, no roles. Only a gateway
with the token derived from the internal secret may call it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy.exc import SQLAlchemyError
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from tallygate.config.snapshot import Snapshot
from tallygate.controlplane.snapshots import compile_config
from tallygate.store import lookups
from tallygate.store.repositories import OrgScope

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractAsyncContextManager

    from sqlalchemy.ext.asyncio import AsyncConnection
    from starlette.requests import Request

    from tallygate.config.signing import InternalSecrets

    type Transaction = Callable[[], AbstractAsyncContextManager[AsyncConnection]]

logger = logging.getLogger(__name__)

SNAPSHOT_PATH = "/internal/v1/snapshot"
SIGNATURE_HEADER = "x-tallygate-signature"
VERSION_HEADER = "x-tallygate-config-version"


@dataclass(frozen=True)
class InternalServices:
    read: Transaction
    """A `REPEATABLE READ` transaction, so that a snapshot sees one state of the store."""
    write: Transaction
    secrets: InternalSecrets = field(repr=False)


def create_internal_app(services: InternalServices) -> Starlette:
    async def snapshot(request: Request) -> Response:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not services.secrets.accepts_token(token.strip()):
            return _error(401, "unauthenticated", "send the snapshot token as a bearer token")
        try:
            async with services.read() as connection:
                org = await lookups.the_organization(connection)
                if org is None:
                    # Never an empty snapshot: it would take every key away.
                    return _error(503, "no_organization", "run `tallygate bootstrap` first")
                config = await compile_config(OrgScope(connection, org))
            digest = config.sha256()
            tag = f'"{digest}"'
            if tag in _tags(request.headers.get("if-none-match", "")):
                return Response(status_code=304, headers={"etag": tag})
            async with services.write() as connection:
                version = await OrgScope(connection, org).config_versions.record(
                    bytes.fromhex(digest)
                )
        except (SQLAlchemyError, OSError) as error:
            logger.warning("cannot compile a snapshot: %s", type(error).__name__)
            return _error(503, "store_unavailable", "the store cannot be read")
        data = Snapshot.of(config, version).canonical()
        return Response(
            data,
            media_type="application/json",
            headers={
                "etag": tag,
                SIGNATURE_HEADER: services.secrets.sign(data),
                VERSION_HEADER: str(version),
                "cache-control": "no-store",
            },
        )

    async def healthy(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    return Starlette(
        routes=[
            Route(SNAPSHOT_PATH, snapshot, methods=["GET"]),
            Route("/healthz", healthy, methods=["GET"]),
        ]
    )


def _tags(header: str) -> set[str]:
    return {part.strip().removeprefix("W/") for part in header.split(",")}


def _error(status: int, kind: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"type": kind, "message": message}}, status_code=status)
