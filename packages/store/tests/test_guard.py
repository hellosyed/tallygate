"""The guard on its own, statement by statement. No database needed.

These run with the store's integration tests, where the store's coverage is measured.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import bindparam, delete, insert, or_, select, text, true, update
from sqlalchemy.schema import CreateTable

from tallygate import store
from tallygate.store import schema
from tallygate.store.guard import LOOKUP_OPTION, LOOKUPS, UnscopedStatementError, check

if TYPE_CHECKING:
    from sqlalchemy.sql.elements import ColumnElement

pytestmark = pytest.mark.integration

ORG = uuid.uuid4()
OTHER = uuid.uuid4()
teams, projects = schema.teams, schema.projects
ALIAS = teams.alias("t")


def ours(table: schema.StoreTable) -> ColumnElement[bool]:
    return table.c.org_id == ORG


ALLOWED = {
    "select": select(teams).where(ours(teams), teams.c.name == "a"),
    "filter second": select(teams).where(teams.c.name == "a", ours(teams)),
    "value first": select(teams).where(bindparam("org", ORG) == teams.c.org_id),
    "join with both filtered": select(projects)
    .join(teams, projects.c.team_id == teams.c.id)
    .where(ours(projects), ours(teams)),
    "filtered subquery": select(projects).where(
        ours(projects),
        projects.c.team_id.in_(select(teams.c.id).where(ours(teams))),
    ),
    "organisation by its id": select(schema.organizations).where(schema.organizations.c.id == ORG),
    "alias": select(ALIAS).where(ALIAS.c.org_id == ORG),
    "nothing from a table": select(true()),
    "update": update(teams).where(ours(teams)).values(name="b"),
    "delete": delete(teams).where(ours(teams), teams.c.id == ORG),
}

REFUSED = {
    "no filter": select(teams),
    "another organisation": select(teams).where(teams.c.org_id == OTHER),
    "filter inside OR": select(teams).where(or_(ours(teams), teams.c.name == "a")),
    "other column": select(teams).where(teams.c.id == ORG),
    "not equal": select(teams).where(teams.c.org_id != ORG),
    "join with one filtered": select(projects)
    .join(teams, projects.c.team_id == teams.c.id)
    .where(ours(projects)),
    "unfiltered subquery": select(projects).where(
        ours(projects), projects.c.team_id.in_(select(teams.c.id))
    ),
    "filter on the other table": select(projects, teams).where(
        ours(teams), ours(projects) | true()
    ),
    "update everything": update(teams).values(name="b"),
    "move to another organisation": update(teams).where(ours(teams)).values(org_id=OTHER),
    "delete everything": delete(teams),
    "text": text("SELECT * FROM teams"),
    "plain string": "SELECT 1",
    "table definition": CreateTable(teams),
    "insert with inline values": insert(teams).values(id=ORG, org_id=ORG, name="a"),
    "insert from a query": insert(teams).from_select(
        ["id", "org_id", "name"], select(teams.c.id, teams.c.org_id, teams.c.name)
    ),
}


@pytest.mark.parametrize("statement", ALLOWED.values(), ids=ALLOWED.keys())
def test_statements_that_stay_in_their_organisation(statement: object) -> None:
    check(statement, [{}], org=ORG)


@pytest.mark.parametrize("statement", REFUSED.values(), ids=REFUSED.keys())
def test_statements_that_could_leave_it(statement: object) -> None:
    with pytest.raises(UnscopedStatementError):
        check(statement, [{}], org=ORG)


def test_every_inserted_row_belongs_to_the_organisation() -> None:
    statement = insert(teams)
    check(statement, [{"org_id": ORG, "name": "a"}, {"org_id": ORG, "name": "b"}], org=ORG)
    for rows in ([{"org_id": OTHER}], [{"org_id": ORG}, {"org_id": OTHER}], [{"name": "a"}]):
        with pytest.raises(UnscopedStatementError, match="another org"):
            check(statement, rows, org=ORG)


def test_an_update_cannot_move_rows_through_its_parameters() -> None:
    with pytest.raises(UnscopedStatementError, match="cannot be changed"):
        check(update(teams).where(ours(teams)), [{"org_id": OTHER}], org=ORG)


def test_a_connection_must_serve_an_organisation() -> None:
    with pytest.raises(UnscopedStatementError, match="serves no organisation"):
        check(ALLOWED["select"], [{}])
    with pytest.raises(UnscopedStatementError, match="serves no organisation"):
        check(ALLOWED["select"], [{}], org=str(ORG))


def test_lookups_are_named_and_only_read() -> None:
    assert {
        "the organization",
        "user by email",
        "api key by prefix",
        "admin token by prefix",
        "session by id",
    } == LOOKUPS
    check(select(schema.users), [{}], lookup="user by email")
    with pytest.raises(UnscopedStatementError, match="not a known lookup"):
        check(select(schema.users), [{}], lookup="everything")
    with pytest.raises(UnscopedStatementError, match="can only read"):
        check(delete(schema.users), [{}], lookup="user by email")


def test_a_table_outside_the_store_is_refused() -> None:
    from sqlalchemy import Column, Integer, MetaData, Table  # noqa: PLC0415

    elsewhere = Table("elsewhere", MetaData(), Column("org_id", Integer))
    with pytest.raises(UnscopedStatementError, match="not a table of the store"):
        check(select(elsewhere).where(elsewhere.c.org_id == ORG), [{}], org=ORG)


def test_each_lookup_has_one_function() -> None:
    """A statement named as a lookup reads without a filter, so only `lookups.py` may name one."""
    packages = Path(__file__).parents[2]
    sources = sorted(packages.glob("*/src/**/*.py"))
    searched = {path.relative_to(packages).parts[0] for path in sources}
    assert searched == {path.parent.name for path in packages.glob("*/src")}
    assert "store" in searched
    allowed = {"guard.py", "lookups.py"}
    words = [*LOOKUPS, "LOOKUP_OPTION", LOOKUP_OPTION]
    for path in sources:
        code = path.read_text()
        if path.name not in allowed:
            assert not [word for word in words if word in code], path
    code = (Path(store.__file__).parent / "lookups.py").read_text()
    for name in LOOKUPS:
        assert code.count(f'"{name}"') == 1, name
    assert code.count("LOOKUP_OPTION") == 2


def test_savepoints_touch_no_table() -> None:
    from sqlalchemy.sql.elements import (  # noqa: PLC0415
        ReleaseSavepointClause,
        RollbackToSavepointClause,
        SavepointClause,
    )

    for clause in (SavepointClause, ReleaseSavepointClause, RollbackToSavepointClause):
        check(clause("sa_savepoint_1"), [{}])
