"""Migrations against real Postgres: up, down and up again, and the same shape as the code."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import insert, inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tallygate.store import schema
from tallygate.store.migrate import BASE, downgrade, upgrade

if TYPE_CHECKING:
    from sqlalchemy import Connection
    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


def differences(connection: Connection) -> list[object]:
    """What Alembic sees: tables, columns, types, defaults, keys and indexes. Not checks."""
    context = MigrationContext.configure(
        connection, opts={"compare_type": True, "compare_server_default": True}
    )
    return list(compare_metadata(context, schema.metadata))


async def tables(connection: AsyncConnection) -> set[str]:
    return set(await connection.run_sync(lambda sync: inspect(sync).get_table_names()))


async def functions(connection: AsyncConnection) -> set[str]:
    result = await connection.execute(
        text("SELECT proname FROM pg_proc WHERE pronamespace = 'public'::regnamespace")
    )
    return set(result.scalars())


async def test_migrations_run_up_down_and_up_again(empty_engine: AsyncEngine) -> None:
    await upgrade(empty_engine)
    async with empty_engine.connect() as connection:
        assert await tables(connection) == {*schema.metadata.tables, "alembic_version"}
        assert await functions(connection) == {"audit_events_insert_only"}

    await downgrade(empty_engine, BASE)
    async with empty_engine.connect() as connection:
        assert await tables(connection) == {"alembic_version"}
        assert await functions(connection) == set()

    await upgrade(empty_engine)
    async with empty_engine.connect() as connection:
        assert await connection.run_sync(differences) == []


async def test_the_migrated_database_matches_the_code(engine: AsyncEngine) -> None:
    async with engine.connect() as connection:
        assert await connection.run_sync(differences) == []


async def add_organization(connection: AsyncConnection, slug: str = "acme") -> uuid.UUID:
    org = uuid.uuid4()
    await connection.execute(
        insert(schema.organizations).values(id=org, name=slug.title(), slug=slug)
    )
    return org


async def add_audit_event(connection: AsyncConnection, org: uuid.UUID) -> None:
    await connection.execute(
        insert(schema.audit_events).values(
            id=uuid.uuid4(), org_id=org, actor_type="system", action="create", target_type="team"
        )
    )


async def test_every_table_but_organizations_carries_the_organisation(engine: AsyncEngine) -> None:
    def columns(sync: Connection) -> dict[str, dict[str, bool]]:
        found = inspect(sync)
        return {
            table: {column["name"]: column["nullable"] for column in found.get_columns(table)}
            for table in found.get_table_names()
            if table != "alembic_version"
        }

    async with engine.connect() as connection:
        found = await connection.run_sync(columns)
    assert len(found) == len(schema.metadata.tables)
    for table, nullable in found.items():
        if table == "organizations":
            assert schema.ORG_COLUMN not in nullable
        else:
            assert nullable.get(schema.ORG_COLUMN) is False, table


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE audit_events SET action = 'nothing happened'",
        "DELETE FROM audit_events",
        "TRUNCATE audit_events",
        "TRUNCATE audit_events CASCADE",
    ],
)
async def test_the_audit_log_is_insert_only(engine: AsyncEngine, change: str) -> None:
    async with engine.begin() as connection:
        await add_audit_event(connection, await add_organization(connection))
    async with engine.begin() as connection:
        with pytest.raises(DBAPIError, match="audit_events is insert-only"):
            await connection.execute(text(change))
    async with engine.connect() as connection:
        count = await connection.scalar(text("SELECT count(*) FROM audit_events"))
    assert count == 1


async def test_an_installation_has_one_organization(engine: AsyncEngine) -> None:
    async with engine.begin() as connection:
        await add_organization(connection)
    async with engine.begin() as connection:
        with pytest.raises(IntegrityError, match="uq_organizations_singleton"):
            await add_organization(connection, "other")


async def test_rows_cannot_refer_to_another_organization(engine: AsyncEngine) -> None:
    """Possible only once the rule of one organisation is lifted, as this test does."""
    async with engine.begin() as connection:
        await connection.execute(
            text("ALTER TABLE organizations DROP CONSTRAINT uq_organizations_singleton")
        )
        ours, theirs = await add_organization(connection), await add_organization(connection, "b")
        their_team = uuid.uuid4()
        await connection.execute(
            insert(schema.teams).values(id=their_team, org_id=theirs, name="search")
        )
    async with engine.begin() as connection:
        with pytest.raises(IntegrityError, match="fk_projects_org_id_team_id"):
            await connection.execute(
                insert(schema.projects).values(
                    id=uuid.uuid4(), org_id=ours, team_id=their_team, name="app"
                )
            )


DEPLOYMENT = {
    "name": "model",
    "upstream_model": "model",
    "capabilities": ["chat"],
    "max_output_tokens": 1000,
    "price_input_per_mtok": 1,
    "price_output_per_mtok": 1,
}


@pytest.mark.parametrize(
    ("change", "constraint"),
    [
        ({"price_input_per_mtok": -1}, "ck_deployments_not_negative"),
        ({"price_audio_output_per_mtok": -1}, "ck_deployments_not_negative"),
        ({"max_output_tokens": None}, "ck_deployments_chat_output_limit"),
        ({"capabilities": []}, "ck_deployments_capabilities"),
        ({"capabilities": ["chat", "telepathy"]}, "ck_deployments_capabilities"),
        ({"name": "Not A Name"}, "ck_deployments_name"),
    ],
)
async def test_the_database_refuses_impossible_deployments(
    engine: AsyncEngine, change: dict[str, object], constraint: str
) -> None:
    async with engine.begin() as connection:
        org = await add_organization(connection)
        provider = uuid.uuid4()
        await connection.execute(
            insert(schema.providers).values(id=provider, org_id=org, name="fake", type="fake")
        )
    async with engine.begin() as connection:
        with pytest.raises(IntegrityError, match=constraint):
            await connection.execute(
                insert(schema.deployments).values(
                    id=uuid.uuid4(), org_id=org, provider_id=provider, **{**DEPLOYMENT, **change}
                )
            )
