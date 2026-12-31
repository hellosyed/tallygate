"""The internal API that gateways fetch snapshots from (ADR 0021)."""

from __future__ import annotations

import os
import signal
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import anyio
import httpx2
import pytest
from sqlalchemy.exc import OperationalError
from starlette.applications import Starlette

from tallygate.config.budget_state import BUDGET_STATE_PATH, SettledTotal, read_budget_state
from tallygate.config.signing import InternalSecrets, generate_internal_secret
from tallygate.config.snapshot import read_signed
from tallygate.controlplane import command
from tallygate.controlplane.internal import (
    SIGNATURE_HEADER,
    SNAPSHOT_PATH,
    VERSION_HEADER,
    InternalServices,
    create_internal_app,
)
from tallygate.core.clock import ManualClock
from tallygate.store import guard, records, schema
from tallygate.store.repositories import OrgScope

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import uvicorn
    from sqlalchemy.ext.asyncio import AsyncConnection

    from tallygate.controlplane.context import Services

    from .conftest import World

pytestmark = [pytest.mark.integration, pytest.mark.anyio]

INTERNAL = "http://internal.test"
NOW = datetime(2027, 1, 31, 12, tzinfo=UTC)
PATHS = pytest.mark.parametrize("path", [SNAPSHOT_PATH, BUDGET_STATE_PATH])


@pytest.fixture
def keys() -> InternalSecrets:
    return InternalSecrets.parse(generate_internal_secret())


@pytest.fixture
async def internal(
    connection: AsyncConnection, keys: InternalSecrets
) -> AsyncIterator[httpx2.AsyncClient]:
    @asynccontextmanager
    async def savepoint() -> AsyncIterator[AsyncConnection]:
        async with connection.begin_nested():
            yield connection

    services = InternalServices(
        read=savepoint, write=savepoint, secrets=keys, clock=ManualClock(NOW)
    )
    app = create_internal_app(services)
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url=INTERNAL
    ) as client:
        yield client


def bearer(keys: InternalSecrets) -> dict[str, str]:
    return {"authorization": f"Bearer {keys.token()}"}


@PATHS
@pytest.mark.parametrize(
    "headers",
    [{}, {"authorization": "Bearer wrong"}, {"authorization": "Basic abc"}],
)
async def test_only_gateways_with_the_token(
    internal: httpx2.AsyncClient, world: World, headers: dict[str, str], path: str
) -> None:
    answer = await internal.get(path, headers=headers)
    assert (answer.status_code, answer.json()["error"]["type"]) == (401, "unauthenticated")


@PATHS
async def test_never_an_empty_answer(
    internal: httpx2.AsyncClient, keys: InternalSecrets, path: str
) -> None:
    answer = await internal.get(path, headers=bearer(keys))
    assert (answer.status_code, answer.json()["error"]["type"]) == (503, "no_organization")


async def test_versions_and_etags(
    internal: httpx2.AsyncClient,
    keys: InternalSecrets,
    world: World,
    services: Services,
    connection: AsyncConnection,
) -> None:
    first = await internal.get(SNAPSHOT_PATH, headers=bearer(keys))
    assert first.status_code == 200, first.text
    snapshot = read_signed(first.content, first.headers[SIGNATURE_HEADER], keys)
    assert snapshot.version == 1
    assert first.headers[VERSION_HEADER] == "1"
    assert first.headers["etag"] == f'"{snapshot.sha256}"'
    assert first.headers["cache-control"] == "no-store"
    assert snapshot.config.org == world.org.id

    again = await internal.get(SNAPSHOT_PATH, headers=bearer(keys))
    assert again.content == first.content
    unchanged = await internal.get(
        SNAPSHOT_PATH, headers=bearer(keys) | {"if-none-match": first.headers["etag"]}
    )
    assert (unchanged.status_code, unchanged.content) == (304, b"")

    scope = OrgScope(connection, world.org.id)
    await scope.providers.add(
        records.Provider(id=services.ids.new(), name="openai", type="openai", settings={})
    )
    changed = await internal.get(
        SNAPSHOT_PATH, headers=bearer(keys) | {"if-none-match": first.headers["etag"]}
    )
    assert changed.status_code == 200
    newer = read_signed(changed.content, changed.headers[SIGNATURE_HEADER], keys)
    assert (newer.version, [p.name for p in newer.config.providers]) == (2, ["openai"])


async def test_settled_budgets(
    internal: httpx2.AsyncClient,
    keys: InternalSecrets,
    world: World,
    services: Services,
    connection: AsyncConnection,
) -> None:
    empty = await internal.get(BUDGET_STATE_PATH, headers=bearer(keys))
    assert empty.status_code == 200, empty.text
    assert read_budget_state(empty.content, empty.headers[SIGNATURE_HEADER], keys).totals == ()

    budget = await OrgScope(connection, world.org.id).budgets.add(
        records.Budget(
            id=services.ids.new(),
            name="monthly",
            scope_type="team",
            scope_id=world.team.id,
            period="month",
            limit_micros=1_000_000,
        )
    )
    this_month = datetime(2027, 1, 1, tzinfo=UTC)
    rows = [
        {"org_id": world.org.id, "budget_id": budget.id, "period_start": start, "spent_micros": 7}
        for start in (datetime(2026, 12, 1, tzinfo=UTC), this_month)
    ]
    await connection.execute(
        schema.budget_ledger.insert(), rows, execution_options={guard.ORG_OPTION: world.org.id}
    )
    answer = await internal.get(BUDGET_STATE_PATH, headers=bearer(keys))
    assert answer.headers["cache-control"] == "no-store"
    state = read_budget_state(answer.content, answer.headers[SIGNATURE_HEADER], keys)
    assert state.totals == (
        SettledTotal(budget=budget.id, period_start=this_month, spent_micros=7),
    )


@PATHS
async def test_a_store_that_fails(keys: InternalSecrets, path: str) -> None:
    @asynccontextmanager
    async def broken() -> AsyncIterator[AsyncConnection]:
        raise OperationalError("SELECT 1", {}, Exception("gone"))
        yield  # type: ignore[unreachable]

    app = create_internal_app(InternalServices(read=broken, write=broken, secrets=keys))
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url=INTERNAL
    ) as client:
        answer = await client.get(path, headers=bearer(keys))
    assert (answer.status_code, answer.json()["error"]["type"]) == (503, "store_unavailable")


async def test_one_signal_stops_both_servers() -> None:
    def server() -> uvicorn.Server:
        return command._server(Starlette(), "127.0.0.1", 0)

    servers = [server(), server()]
    async with anyio.create_task_group() as group:
        group.start_soon(command.serve_together, *servers)
        with anyio.fail_after(10):
            # uvicorn sets a flag when it is listening, and has no event to wait on.
            while not all(s.started for s in servers):  # noqa: ASYNC110
                await anyio.sleep(0.01)
        os.kill(os.getpid(), signal.SIGTERM)
    assert all(s.should_exit for s in servers)
