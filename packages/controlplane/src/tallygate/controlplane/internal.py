"""The internal API that gateways fetch snapshots and settled budgets from, on its own port
(ADR 0021 and ADR 0010).

It is not part of the admin API: no OpenAPI description, no client, no roles. Only a gateway
with the token derived from the internal secret may call it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy.exc import SQLAlchemyError
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from tallygate.config.budget_state import BUDGET_STATE_PATH, BudgetState, SettledTotal
from tallygate.config.snapshot import Snapshot
from tallygate.controlplane.snapshots import compile_config
from tallygate.core.clock import SystemClock
from tallygate.store import lookups
from tallygate.store.repositories import OrgScope

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractAsyncContextManager

    from sqlalchemy.ext.asyncio import AsyncConnection
    from starlette.requests import Request

    from tallygate.config.signing import InternalSecrets
    from tallygate.core.clock import Clock

    type Transaction = Callable[[], AbstractAsyncContextManager[AsyncConnection]]

logger = logging.getLogger(__name__)

SNAPSHOT_PATH = "/internal/v1/snapshot"
SIGNATURE_HEADER = "x-tallygate-signature"
VERSION_HEADER = "x-tallygate-config-version"

_LONGEST_PERIOD = timedelta(days=32)
"""Longer than any period of a budget, so that the current one is always told."""


@dataclass(frozen=True)
class InternalServices:
    read: Transaction
    """A `REPEATABLE READ` transaction, so that a snapshot sees one state of the store."""
    write: Transaction
    secrets: InternalSecrets = field(repr=False)
    clock: Clock = field(default_factory=SystemClock)


def create_internal_app(services: InternalServices) -> Starlette:
    def is_gateway(request: Request) -> bool:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        return scheme.lower() == "bearer" and services.secrets.accepts_token(token.strip())

    async def snapshot(request: Request) -> Response:
        if not is_gateway(request):
            return _unauthenticated()
        try:
            async with services.read() as connection:
                org = await lookups.the_organization(connection)
                if org is None:
                    # Never an empty snapshot: it would take every key away.
                    return _no_organization()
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
            return _store_unavailable()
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

    async def budget_state(request: Request) -> Response:
        if not is_gateway(request):
            return _unauthenticated()
        since = services.clock.now() - _LONGEST_PERIOD
        try:
            async with services.read() as connection:
                org = await lookups.the_organization(connection)
                if org is None:
                    return _no_organization()
                settled = await OrgScope(connection, org).budget_ledger.since(since)
        except (SQLAlchemyError, OSError) as error:
            logger.warning("cannot read the settled budgets: %s", type(error).__name__)
            return _store_unavailable()
        data = BudgetState(
            totals=tuple(
                SettledTotal(
                    budget=one.budget_id,
                    period_start=one.period_start,
                    spent_micros=one.spent_micros,
                )
                for one in settled
            )
        ).to_json()
        return Response(
            data,
            media_type="application/json",
            headers={SIGNATURE_HEADER: services.secrets.sign(data), "cache-control": "no-store"},
        )

    async def healthy(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    return Starlette(
        routes=[
            Route(SNAPSHOT_PATH, snapshot, methods=["GET"]),
            Route(BUDGET_STATE_PATH, budget_state, methods=["GET"]),
            Route("/healthz", healthy, methods=["GET"]),
        ]
    )


def _tags(header: str) -> set[str]:
    return {part.strip().removeprefix("W/") for part in header.split(",")}


def _unauthenticated() -> JSONResponse:
    return _error(401, "unauthenticated", "send the snapshot token as a bearer token")


def _no_organization() -> JSONResponse:
    return _error(503, "no_organization", "run `tallygate bootstrap` first")


def _store_unavailable() -> JSONResponse:
    return _error(503, "store_unavailable", "the store cannot be read")


def _error(status: int, kind: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"type": kind, "message": message}}, status_code=status)
