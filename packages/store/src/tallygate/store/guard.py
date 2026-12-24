"""The check that every statement is about one organisation (ADR 0016).

It runs on the engine, before a statement reaches Postgres, in production as in tests. A
statement that cannot show it stays inside its organisation is refused.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final
from uuid import UUID

from sqlalchemy import Delete, Insert, Select, Table, Update, event
from sqlalchemy.sql import operators, visitors
from sqlalchemy.sql.elements import (
    BinaryExpression,
    BindParameter,
    BooleanClauseList,
    ColumnClause,
    ColumnElement,
    ReleaseSavepointClause,
    RollbackToSavepointClause,
    SavepointClause,
)
from sqlalchemy.sql.selectable import Alias, Join

from tallygate.store.schema import ORG_COLUMN, metadata, organizations

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sqlalchemy import Connection
    from sqlalchemy.ext.asyncio import AsyncEngine

    from tallygate.store.schema import Source

ORG_OPTION: Final = "tallygate_org"
"""The execution option that holds the organisation a connection serves."""
LOOKUP_OPTION: Final = "tallygate_lookup"
"""The execution option that names one of `LOOKUPS`."""

LOOKUPS: Final = frozenset(
    {
        "the organization",
        "user by email",
        "api key by prefix",
        "admin token by prefix",
        "session by id",
    }
)
"""Reads that happen before anyone knows the organisation. Each is used by one function in
`tallygate.store.lookups`, and a test keeps it that way."""

_ORG_COLUMNS: Final = {
    table: (table.c.id if table is organizations else table.c[ORG_COLUMN])
    for table in metadata.tables.values()
}


class UnscopedStatementError(Exception):
    """A statement could not show that it stays inside its organisation."""


def install(engine: AsyncEngine) -> None:
    """Check every statement that the engine runs from now on."""
    event.listen(engine.sync_engine, "before_execute", _before_execute)


def _before_execute(
    connection: Connection,
    statement: object,
    multiparams: Sequence[Mapping[str, object]],
    params: Mapping[str, object],
    execution_options: Mapping[str, object],
) -> None:
    options = {**connection.get_execution_options(), **execution_options}
    rows = list(multiparams) or [params]
    check(statement, rows, org=options.get(ORG_OPTION), lookup=options.get(LOOKUP_OPTION))


_SAVEPOINTS: Final = (SavepointClause, ReleaseSavepointClause, RollbackToSavepointClause)


def check(
    statement: object,
    rows: Sequence[Mapping[str, object]],
    *,
    org: object = None,
    lookup: object = None,
) -> None:
    """Raise `UnscopedStatementError` unless `statement` stays inside `org`.

    `rows` are the parameters it is executed with, one mapping for each row of an insert.
    Savepoints pass: SQLAlchemy sends them as statements, and they touch no table.
    """
    if isinstance(statement, _SAVEPOINTS):
        return
    if lookup is not None:
        if lookup not in LOOKUPS:
            raise UnscopedStatementError(f"{lookup!r} is not a known lookup")
        if not isinstance(statement, Select):
            raise UnscopedStatementError("a lookup can only read")
        return
    if not isinstance(org, UUID):
        raise UnscopedStatementError("the connection serves no organisation")
    _check_scoped(statement, rows, org)


def _check_scoped(statement: object, rows: Sequence[Mapping[str, object]], org: UUID) -> None:
    if isinstance(statement, Insert):
        _check_insert(statement, rows, org)
    elif isinstance(statement, (Update, Delete)):
        _check_filtered(statement.table, statement.whereclause, org)
        if isinstance(statement, Update):
            _check_update(statement, rows)
    elif not isinstance(statement, Select):
        raise UnscopedStatementError(f"{type(statement).__name__} statements are not allowed")
    # Every query inside the statement, the statement itself included, is checked alone.
    for element in visitors.iterate(statement):
        if isinstance(element, Select):
            for source in _sources(element.get_final_froms()):
                _check_filtered(source, element.whereclause, org)
        elif isinstance(element, (Insert, Update, Delete)) and element is not statement:
            raise UnscopedStatementError("a statement cannot contain another that writes")


def org_condition(source: Source, criterion: ColumnElement[bool], org: UUID) -> bool:
    """Whether `criterion` is `<source>.org_id = <org>`, in either order."""
    if not isinstance(criterion, BinaryExpression) or criterion.operator is not operators.eq:
        return False
    sides = (criterion.left, criterion.right)
    for column, value in (sides, sides[::-1]):
        if (
            isinstance(column, ColumnClause)
            and column.table is source
            and column.name == _org_column(source).name
            and isinstance(value, BindParameter)
            and value.effective_value == org
        ):
            return True
    return False


def conjuncts(criterion: ColumnElement[bool] | None) -> list[ColumnElement[bool]]:
    """The conditions joined by `AND` at the top of a `WHERE` clause."""
    if criterion is None:
        return []
    if isinstance(criterion, BooleanClauseList) and criterion.operator is operators.and_:
        return [part for clause in criterion.clauses for part in conjuncts(clause)]
    return [criterion]


def _org_column(source: Source) -> ColumnClause[object]:
    table = source.element if isinstance(source, Alias) else source
    if not isinstance(table, Table) or table not in _ORG_COLUMNS:
        raise UnscopedStatementError(f"{source} is not a table of the store")
    return _ORG_COLUMNS[table]


def _sources(froms: Sequence[Source]) -> list[Source]:
    """Tables and aliases of tables. Subqueries are checked as queries of their own."""
    found: list[Source] = []
    for source in froms:
        if isinstance(source, Join):
            found += _sources([source.left, source.right])
        elif isinstance(source, Table) or (
            isinstance(source, Alias) and isinstance(source.element, Table)
        ):
            found.append(source)
    return found


def _check_filtered(source: Source, where: ColumnElement[bool] | None, org: UUID) -> None:
    _org_column(source)
    if not any(org_condition(source, part, org) for part in conjuncts(where)):
        raise UnscopedStatementError(f"{source} is read or changed without `{ORG_COLUMN} = org`")


def _check_insert(statement: Insert, rows: Sequence[Mapping[str, object]], org: UUID) -> None:
    column = _org_column(statement.table)
    inline = statement.compile().params
    if any(value is not None for value in inline.values()):
        raise UnscopedStatementError("insert values as parameters, not in the statement")
    for row in rows:
        if row.get(column.name) != org:
            raise UnscopedStatementError(f"a row for {statement.table} belongs to another org")


def _check_update(statement: Update, rows: Sequence[Mapping[str, object]]) -> None:
    column = _org_column(statement.table).name
    changed = set(statement.compile().params) | {key for row in rows for key in row}
    if column in changed:
        raise UnscopedStatementError(f"{column} cannot be changed")
