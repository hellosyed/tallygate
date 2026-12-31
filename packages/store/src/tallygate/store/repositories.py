"""Reading and writing one organisation's rows.

Every method filters on the organisation of its `OrgScope`, and the guard in
`tallygate.store.guard` refuses any statement that does not. Transactions belong to the
caller: open one on the engine, then make a scope on its connection.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, fields
from datetime import timedelta
from typing import TYPE_CHECKING, ClassVar, Final

from sqlalchemy import and_, case, delete, func, insert, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from tallygate.store import records, schema
from tallygate.store.guard import ORG_OPTION

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence
    from datetime import datetime
    from uuid import UUID

    from sqlalchemy import Executable, Result, RowMapping
    from sqlalchemy.ext.asyncio import AsyncConnection
    from sqlalchemy.sql.elements import ColumnElement

    from tallygate.store.schema import StoreTable

MAX_PAGE: Final = 500
_SET_BY_THE_DATABASE: Final = frozenset(
    {"created_at", "updated_at", "version", "at", "last_seen_at"}
)
"""Columns the database fills in when a record leaves them out."""


class NotFoundError(Exception):
    """No row with that key in this organisation."""


class VersionConflictError(Exception):
    """The row has changed since the version the caller read."""


class _Scoped:
    def __init__(self, connection: AsyncConnection, org: UUID) -> None:
        self._connection = connection
        self._org = org

    async def _execute(
        self, statement: Executable, rows: Sequence[Mapping[str, object]] | None = None
    ) -> Result[tuple[object, ...]]:
        return await self._connection.execute(
            statement, list(rows) if rows else None, execution_options={ORG_OPTION: self._org}
        )

    async def _rows(self, statement: Executable) -> list[RowMapping]:
        return list((await self._execute(statement)).mappings())

    def _in_org(self, table: StoreTable) -> ColumnElement[bool]:
        return table.c[schema.ORG_COLUMN] == self._org

    def _values(self, record: records.Record) -> dict[str, object]:
        """A record as a row of this organisation, without what the database fills in."""
        values = {
            item.name: getattr(record, item.name)
            for item in fields(record)
            if not (item.name in _SET_BY_THE_DATABASE and getattr(record, item.name) is None)
        }
        return {**values, schema.ORG_COLUMN: self._org}

    def _page(self, table: StoreTable, after: UUID | None, limit: int) -> list[ColumnElement[bool]]:
        if not 0 < limit <= MAX_PAGE:
            raise ValueError(f"limit must be between 1 and {MAX_PAGE}")
        conditions = [self._in_org(table)]
        if after is not None:
            conditions.append(table.c.id > after)
        return conditions


def _check_changes(table: StoreTable, keys: Sequence[str], changes: Mapping[str, object]) -> None:
    fixed = {*keys, schema.ORG_COLUMN, *_SET_BY_THE_DATABASE}
    for name in changes:
        if name in fixed or name not in table.c:
            raise ValueError(f"{name} cannot be changed")


class Repository[Record: records.Record](_Scoped):
    """The rows of one table with an `id`, in one organisation."""

    def __init__(
        self, connection: AsyncConnection, org: UUID, table: StoreTable, record: type[Record]
    ) -> None:
        super().__init__(connection, org)
        self._table = table
        self._record = record

    async def get(self, row_id: UUID) -> Record | None:
        table = self._table
        statement = select(table).where(self._in_org(table), table.c.id == row_id)
        found = await self._rows(statement)
        return self._record.from_row(found[0]) if found else None

    async def list(
        self,
        *,
        after: UUID | None = None,
        limit: int = 100,
        where: Mapping[str, object] = {},
        among: Mapping[str, Collection[object]] = {},
    ) -> list[Record]:
        """In the order rows were made, which is the order of their ids. Pass the last id of
        one page as `after` to read the next. `where` compares columns with values, and
        `among` keeps the rows whose column has one of the values given."""
        table = self._table
        conditions = self._page(table, after, limit)
        conditions += [table.c[name] == value for name, value in where.items()]
        conditions += [table.c[name].in_(list(values)) for name, values in among.items()]
        statement = select(table).where(*conditions).order_by(table.c.id).limit(limit)
        return [self._record.from_row(row) for row in await self._rows(statement)]

    async def add(self, record: Record) -> Record:
        """Insert the row and return it as stored, with what the database filled in."""
        result = await self._execute(
            insert(self._table).returning(self._table), [self._values(record)]
        )
        return self._record.from_row(result.mappings().one())

    async def update(
        self, row_id: UUID, changes: Mapping[str, object], *, expected_version: int | None = None
    ) -> Record:
        """Change some columns. With `expected_version`, only if nobody else changed it."""
        table = self._table
        _check_changes(table, ["id"], changes)
        conditions = [self._in_org(table), table.c.id == row_id]
        if expected_version is not None:
            conditions.append(table.c.version == expected_version)
        statement = (
            update(table)
            .where(*conditions)
            .values(**changes, version=table.c.version + 1, updated_at=func.now())
            .returning(table)
        )
        found = await self._rows(statement)
        if not found:
            raise await self._missing(row_id)
        return self._record.from_row(found[0])

    async def delete(self, row_id: UUID, *, expected_version: int | None = None) -> None:
        table = self._table
        conditions = [self._in_org(table), table.c.id == row_id]
        if expected_version is not None:
            conditions.append(table.c.version == expected_version)
        if not await self._rows(delete(table).where(*conditions).returning(table.c.id)):
            raise await self._missing(row_id)

    async def _missing(self, row_id: UUID) -> Exception:
        if await self.get(row_id) is None:
            return NotFoundError(f"no {self._table.name} row {row_id}")
        return VersionConflictError(f"{self._table.name} row {row_id} has changed")


class Users(Repository[records.User]):
    """People, with what signing in needs on top."""

    def __init__(self, connection: AsyncConnection, org: UUID) -> None:
        super().__init__(connection, org, schema.users, records.User)

    async def signed_in(self, user_id: UUID, *, password_hash: str | None = None) -> None:
        """After a good password: store a newer hash of it, if there is one."""
        if password_hash is None:
            return
        table = schema.users
        values: dict[str, object] = {"password_hash": password_hash}
        statement = (
            update(table)
            .where(self._in_org(table), table.c.id == user_id)
            .values(**values)
            .returning(table.c.id)
        )
        if not await self._rows(statement):
            raise NotFoundError(f"no users row {user_id}")

    async def in_team(self, team_id: UUID) -> list[records.User]:
        """The team's members, in id order."""
        users, memberships = schema.users, schema.memberships
        members = select(memberships.c.user_id).where(
            self._in_org(memberships), memberships.c.team_id == team_id
        )
        statement = (
            select(users).where(self._in_org(users), users.c.id.in_(members)).order_by(users.c.id)
        )
        return [records.User.from_row(row) for row in await self._rows(statement)]


class ApiKeys(Repository[records.ApiKey]):
    def __init__(self, connection: AsyncConnection, org: UUID) -> None:
        super().__init__(connection, org, schema.api_keys, records.ApiKey)

    async def in_teams(
        self, team_ids: Collection[UUID], *, after: UUID | None = None, limit: int = 100
    ) -> list[records.ApiKey]:
        """A page of the keys of these teams' projects."""
        keys, projects = schema.api_keys, schema.projects
        owned = select(projects.c.id).where(
            self._in_org(projects), projects.c.team_id.in_(list(team_ids))
        )
        statement = (
            select(keys)
            .where(*self._page(keys, after, limit), keys.c.project_id.in_(owned))
            .order_by(keys.c.id)
            .limit(limit)
        )
        return [records.ApiKey.from_row(row) for row in await self._rows(statement)]


class Sessions(_Scoped):
    """People signed in to the admin API."""

    async def add(self, session: records.Session) -> records.Session:
        table = schema.sessions
        result = await self._execute(insert(table).returning(table), [self._values(session)])
        return records.Session.from_row(result.mappings().one())

    async def seen(self, session_id: UUID, *, idle: timedelta) -> records.Session | None:
        """Mark the session used now, if it is still open. `None` if it has ended."""
        table = schema.sessions
        now = func.now()
        statement = (
            update(table)
            .where(
                self._in_org(table),
                table.c.id == session_id,
                table.c.ended_at.is_(None),
                table.c.expires_at > now,
                table.c.last_seen_at > now - idle,
            )
            .values(last_seen_at=now)
            .returning(table)
        )
        found = await self._rows(statement)
        return records.Session.from_row(found[0]) if found else None

    async def end(self, session_id: UUID) -> None:
        table = schema.sessions
        statement = (
            update(table)
            .where(self._in_org(table), table.c.id == session_id, table.c.ended_at.is_(None))
            .values(ended_at=func.now())
        )
        await self._execute(statement)

    async def end_all(self, user_id: UUID) -> None:
        """End every open session of a person, such as when their password changes."""
        table = schema.sessions
        statement = (
            update(table)
            .where(self._in_org(table), table.c.user_id == user_id, table.c.ended_at.is_(None))
            .values(ended_at=func.now())
        )
        await self._execute(statement)


class Organizations(_Scoped):
    """The organisation itself. Its own id is what the guard checks."""

    async def get(self) -> records.Organization | None:
        table = schema.organizations
        found = await self._rows(select(table).where(table.c.id == self._org))
        return records.Organization.from_row(found[0]) if found else None

    async def lock(self) -> None:
        """Hold the organisation's row until the transaction ends, so that two holders wait for
        each other.

        `FOR NO KEY UPDATE` still lets other transactions add rows that refer to the
        organisation, such as audit events, which take `FOR KEY SHARE` on it.
        """
        table = schema.organizations
        statement = (
            select(table.c.id).where(table.c.id == self._org).with_for_update(key_share=True)
        )
        if not await self._rows(statement):
            raise NotFoundError(f"no organizations row {self._org}")

    async def add(self, organization: records.Organization) -> records.Organization:
        """Create the organisation this scope serves."""
        if organization.id != self._org:
            raise ValueError("a scope can only create its own organisation")
        values = self._values(organization)
        del values[schema.ORG_COLUMN]
        table = schema.organizations
        result = await self._execute(insert(table).returning(table), [values])
        return records.Organization.from_row(result.mappings().one())

    async def update(
        self, changes: Mapping[str, object], *, expected_version: int | None = None
    ) -> records.Organization:
        table = schema.organizations
        _check_changes(table, ["id", "singleton"], changes)
        conditions = [table.c.id == self._org]
        if expected_version is not None:
            conditions.append(table.c.version == expected_version)
        statement = (
            update(table)
            .where(*conditions)
            .values(**changes, version=table.c.version + 1, updated_at=func.now())
            .returning(table)
        )
        found = await self._rows(statement)
        if found:
            return records.Organization.from_row(found[0])
        if await self.get() is None:
            raise NotFoundError("the organisation does not exist yet")
        raise VersionConflictError("the organisation has changed")


class Memberships(_Scoped):
    """Who is in which team, with what role."""

    def _key(self, team_id: UUID, user_id: UUID) -> list[ColumnElement[bool]]:
        table = schema.memberships
        return [self._in_org(table), table.c.team_id == team_id, table.c.user_id == user_id]

    async def get(self, team_id: UUID, user_id: UUID) -> records.Membership | None:
        found = await self._rows(select(schema.memberships).where(*self._key(team_id, user_id)))
        return records.Membership.from_row(found[0]) if found else None

    async def list(
        self, *, team_id: UUID | None = None, user_id: UUID | None = None
    ) -> list[records.Membership]:
        table = schema.memberships
        conditions = [self._in_org(table)]
        if team_id is not None:
            conditions.append(table.c.team_id == team_id)
        if user_id is not None:
            conditions.append(table.c.user_id == user_id)
        statement = select(table).where(*conditions).order_by(table.c.team_id, table.c.user_id)
        return [records.Membership.from_row(row) for row in await self._rows(statement)]

    async def add(self, membership: records.Membership) -> records.Membership:
        table = schema.memberships
        result = await self._execute(insert(table).returning(table), [self._values(membership)])
        return records.Membership.from_row(result.mappings().one())

    async def set_role(
        self, team_id: UUID, user_id: UUID, role: str, *, expected_version: int | None = None
    ) -> records.Membership:
        table = schema.memberships
        conditions = self._key(team_id, user_id)
        if expected_version is not None:
            conditions.append(table.c.version == expected_version)
        statement = (
            update(table)
            .where(*conditions)
            .values(role=role, version=table.c.version + 1, updated_at=func.now())
            .returning(table)
        )
        found = await self._rows(statement)
        if found:
            return records.Membership.from_row(found[0])
        if await self.get(team_id, user_id) is None:
            raise NotFoundError("no such membership")
        raise VersionConflictError("the membership has changed")

    async def remove(self, team_id: UUID, user_id: UUID) -> None:
        table = schema.memberships
        statement = delete(table).where(*self._key(team_id, user_id)).returning(table.c.team_id)
        if not await self._rows(statement):
            raise NotFoundError("no such membership")


class Controls[Control: records.Record](Repository[Control]):
    """Rate limits or budgets: rows with a scope (ADR 0019)."""

    async def of_teams(
        self, team_ids: Collection[UUID], *, after: UUID | None = None, limit: int = 100
    ) -> list[Control]:
        """A page of those whose scope is one of these teams, or a project or key of theirs."""
        table, projects, keys = self._table, schema.projects, schema.api_keys
        teams = list(team_ids)
        owned_projects = select(projects.c.id).where(
            self._in_org(projects), projects.c.team_id.in_(teams)
        )
        owned_keys = select(keys.c.id).where(
            self._in_org(keys), keys.c.project_id.in_(owned_projects)
        )
        statement = (
            select(table)
            .where(
                *self._page(table, after, limit),
                or_(
                    and_(table.c.scope_type == "team", table.c.scope_id.in_(teams)),
                    and_(table.c.scope_type == "project", table.c.scope_id.in_(owned_projects)),
                    and_(table.c.scope_type == "key", table.c.scope_id.in_(owned_keys)),
                ),
            )
            .order_by(table.c.id)
            .limit(limit)
        )
        return [self._record.from_row(row) for row in await self._rows(statement)]


class _Children[Child: records.Record](_Scoped):
    """Rows that only exist as a list inside a parent, and are replaced as a whole."""

    table: ClassVar[StoreTable]
    parent: ClassVar[str]
    order: ClassVar[tuple[str, ...]]

    def _child(self, row: RowMapping) -> Child:
        raise NotImplementedError

    async def list(self, parent_id: UUID) -> list[Child]:
        table = self.table
        statement = (
            select(table)
            .where(self._in_org(table), table.c[self.parent] == parent_id)
            .order_by(*(table.c[name] for name in self.order))
        )
        return [self._child(row) for row in await self._rows(statement)]

    async def replace(self, parent_id: UUID, children: Sequence[Child]) -> None:
        """Make `children` the whole list. Each must belong to `parent_id`."""
        table = self.table
        rows = [self._values(child) for child in children]
        if any(row[self.parent] != parent_id for row in rows):
            raise ValueError(f"every row must have {self.parent} {parent_id}")
        await self._execute(
            delete(table).where(self._in_org(table), table.c[self.parent] == parent_id)
        )
        if rows:
            await self._execute(insert(table), rows)


class RouteTargets(_Children[records.RouteTarget]):
    table = schema.route_targets
    parent = "route_id"
    order = ("position",)

    def _child(self, row: RowMapping) -> records.RouteTarget:
        return records.RouteTarget.from_row(row)


class PolicyBindings(_Children[records.PolicyBinding]):
    table = schema.policy_bindings
    parent = "policy_id"
    order = ("scope_type", "scope_id")

    def _child(self, row: RowMapping) -> records.PolicyBinding:
        return records.PolicyBinding.from_row(row)


class SignInAttempts(_Scoped):
    """Failed sign-ins by key: an HMAC of an email and address together, or of an address."""

    async def reserve(self, key: bytes, delays: Delays) -> timedelta | None:
        """Count one attempt before the password is checked. `None` if it may go ahead,
        otherwise how long until the next one may, by the database's clock.

        The count goes up in one statement that locks the row until the transaction ends, so
        attempts sent at the same time wait for each other and are all counted.
        """
        table = schema.sign_in_attempts
        # The time of the statement, not of the transaction: attempts can commit in another
        # order than they began.
        now = func.clock_timestamp()
        new = {"org_id": self._org, "key_hmac": key, "failures": 0}
        await self._execute(pg_insert(table).on_conflict_do_nothing(), [new])
        counted = case(
            (table.c.updated_at < now - delays.forget_after, 1), else_=table.c.failures + 1
        )
        statement = (
            update(table)
            .where(self._in_org(table), table.c.key_hmac == key, table.c.next_attempt_at <= now)
            .values(failures=counted, next_attempt_at=now + delays.after(counted), updated_at=now)
            .returning(table.c.failures)
        )
        if await self._rows(statement):
            return None
        waiting = select((table.c.next_attempt_at - now).label("wait")).where(
            self._in_org(table), table.c.key_hmac == key
        )
        found = (await self._rows(waiting))[0]["wait"]
        if not isinstance(found, timedelta):
            raise TypeError("a wait is not a time span")
        return found

    async def forget(self, key: bytes) -> None:
        """Clear the count after a good password."""
        table = schema.sign_in_attempts
        await self._execute(delete(table).where(self._in_org(table), table.c.key_hmac == key))

    async def take_back(self, key: bytes) -> None:
        """Uncount one attempt that turned out to be good."""
        table = schema.sign_in_attempts
        statement = (
            update(table)
            .where(self._in_org(table), table.c.key_hmac == key)
            .values(failures=func.greatest(table.c.failures - 1, 0))
        )
        await self._execute(statement)

    async def forget_old(self, delays: Delays) -> None:
        """Delete counts that have not changed for `forget_after`."""
        table = schema.sign_in_attempts
        statement = delete(table).where(
            self._in_org(table), table.c.updated_at < func.clock_timestamp() - delays.forget_after
        )
        await self._execute(statement)


LONGEST_WAIT = timedelta(days=1)
"""No wait is longer: well inside what a Postgres interval can hold."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Delays:
    """How long a key waits after its failures: none for the first `free`, then `first`,
    doubling each time up to `longest`."""

    free: int
    first: timedelta
    longest: timedelta
    forget_after: timedelta

    def __post_init__(self) -> None:
        if self.free < 1:
            raise ValueError("allow at least one attempt without a wait")
        if not timedelta(0) < self.first <= self.longest <= LONGEST_WAIT:
            raise ValueError(f"waits must be above zero, first <= longest <= {LONGEST_WAIT}")

    @property
    def doublings(self) -> int:
        """The most doublings that matter: after these, the wait is `longest`."""
        return math.ceil(math.log2(self.longest / self.first))

    def after(self, failures: ColumnElement[int]) -> ColumnElement[timedelta]:
        # Postgres works out both sides of `least`, so the exponent is capped first: the
        # doubled wait stays under twice `longest`, however many failures there are.
        exponent = func.least(failures - self.free - 1, self.doublings)
        doubled = func.make_interval(
            0, 0, 0, 0, 0, 0, self.first.total_seconds() * func.power(2, exponent)
        )
        return case(
            (failures <= self.free, literal(timedelta(0))),
            else_=func.least(literal(self.longest), doubled),
        )


class ConfigVersions(_Scoped):
    """Version numbers for the snapshots the control plane serves (ADR 0021)."""

    async def latest(self) -> tuple[int, bytes] | None:
        """The highest version and its SHA-256, if any."""
        table = schema.config_versions
        statement = (
            select(table.c.version, table.c.snapshot_sha256)
            .where(self._in_org(table))
            .order_by(table.c.version.desc())
            .limit(1)
        )
        found = await self._rows(statement)
        if not found:
            return None
        version, digest = found[0]["version"], found[0]["snapshot_sha256"]
        if not isinstance(version, int) or not isinstance(digest, bytes):
            raise TypeError("a config version is not a number and a hash")
        return version, digest

    async def record(self, sha256: bytes, *, attempts: int = 5) -> int:
        """The version of a snapshot: the latest one if it has this hash, otherwise the next.

        Another control plane can take the next number first. Then this one tries again.
        """
        table = schema.config_versions
        for _ in range(attempts):
            latest = await self.latest()
            if latest is not None and latest[1] == sha256:
                return latest[0]
            version = 1 if latest is None else latest[0] + 1
            row = {"org_id": self._org, "version": version, "snapshot_sha256": sha256}
            inserted = await self._execute(
                pg_insert(table).on_conflict_do_nothing().returning(table.c.version), [row]
            )
            if inserted.first() is not None:
                return version
        raise VersionConflictError("other control planes kept taking the next version")


class BudgetLedger(_Scoped):
    """What budgets have spent, by period (ADR 0010)."""

    async def since(self, start: datetime) -> list[records.SettledBudget]:
        """The periods that started then or later."""
        table = schema.budget_ledger
        columns = [table.c[item.name] for item in fields(records.SettledBudget)]
        found = await self._rows(
            select(*columns)
            .where(self._in_org(table), table.c.period_start >= start)
            .order_by(table.c.budget_id, table.c.period_start)
        )
        return [records.SettledBudget(**row) for row in found]


class Scopes(_Scoped):
    """What refers to a scope. A scope is not a foreign key, so nothing else stops a team,
    project or route from being deleted while a limit, budget or policy still applies to it."""

    async def in_use(self, scope_type: str, scope_id: UUID) -> bool:
        for table in (schema.rate_limits, schema.budgets, schema.policy_bindings):
            statement = (
                select(table.c.scope_id)
                .where(
                    self._in_org(table),
                    table.c.scope_type == scope_type,
                    table.c.scope_id == scope_id,
                )
                .limit(1)
            )
            if await self._rows(statement):
                return True
        return False


class AuditLog(_Scoped):
    """Insert-only, here and in the database."""

    async def add(self, event: records.AuditEvent) -> None:
        await self._execute(insert(schema.audit_events), [self._values(event)])

    async def list(
        self, *, after: UUID | None = None, limit: int = 100
    ) -> list[records.AuditEvent]:
        table = schema.audit_events
        statement = (
            select(table).where(*self._page(table, after, limit)).order_by(table.c.id).limit(limit)
        )
        return [records.AuditEvent.from_row(row) for row in await self._rows(statement)]


class OrgScope:
    """One organisation's view of the store, on one connection."""

    def __init__(self, connection: AsyncConnection, org: UUID) -> None:
        self.org = org
        self.organization = Organizations(connection, org)
        self.users = Users(connection, org)
        self.sign_in_attempts = SignInAttempts(connection, org)
        self.sessions = Sessions(connection, org)
        self.teams = Repository(connection, org, schema.teams, records.Team)
        self.memberships = Memberships(connection, org)
        self.projects = Repository(connection, org, schema.projects, records.Project)
        self.api_keys = ApiKeys(connection, org)
        self.admin_tokens = Repository(connection, org, schema.admin_tokens, records.AdminToken)
        self.credentials = Repository(connection, org, schema.credentials, records.Credential)
        self.providers = Repository(connection, org, schema.providers, records.Provider)
        self.deployments = Repository(connection, org, schema.deployments, records.Deployment)
        self.routes = Repository(connection, org, schema.routes, records.Route)
        self.route_targets = RouteTargets(connection, org)
        self.policies = Repository(connection, org, schema.policies, records.Policy)
        self.policy_bindings = PolicyBindings(connection, org)
        self.rate_limits = Controls(connection, org, schema.rate_limits, records.RateLimit)
        self.budgets = Controls(connection, org, schema.budgets, records.Budget)
        self.budget_ledger = BudgetLedger(connection, org)
        self.scopes = Scopes(connection, org)
        self.audit_log = AuditLog(connection, org)
        self.config_versions = ConfigVersions(connection, org)
