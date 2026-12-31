"""Repositories against real Postgres, with two organisations and the guard switched on.

Every statement the repositories send is recorded. The last tests in this module take each
one, remove its organisation filter, and check that the guard then refuses it; and check
that every public method was called, so that "every statement" covers the whole layer.
"""

from __future__ import annotations

import dataclasses
import inspect
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address, ip_network
from typing import TYPE_CHECKING, Final

import anyio
import pytest
from sqlalchemy import Insert, delete, event, func, select, text, true, update
from sqlalchemy.sql import visitors
from sqlalchemy.sql.elements import BinaryExpression, BindParameter, ClauseElement, ColumnClause

from tallygate.store import guard, lookups, records, repositories, schema
from tallygate.store.database import connect
from tallygate.store.repositories import (
    NotFoundError,
    OrgScope,
    Repository,
    VersionConflictError,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence

    from sqlalchemy import Connection
    from sqlalchemy.ext.asyncio import AsyncEngine
    from sqlalchemy.sql.visitors import ExternallyTraversible

    from tallygate.testing.postgres import Databases

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


@dataclasses.dataclass(frozen=True)
class Sent:
    statement: ClauseElement
    rows: list[Mapping[str, object]]
    org: uuid.UUID | None
    lookup: str | None


SENT: Final[list[Sent]] = []
"""Every statement that passed the guard in this module."""
CALLED: Final[set[str]] = set()
"""Every public repository method and lookup that a test called."""

REPOSITORY_CLASSES = (
    repositories.Repository,
    repositories.Users,
    repositories.ApiKeys,
    repositories.Controls,
    repositories.BudgetLedger,
    repositories.Scopes,
    repositories.ConfigVersions,
    repositories.SignInAttempts,
    repositories.Sessions,
    repositories.Organizations,
    repositories.Memberships,
    repositories.RouteTargets,
    repositories.PolicyBindings,
    repositories.AuditLog,
)
LOOKUP_FUNCTIONS = (
    lookups.user_by_email,
    lookups.api_key_by_prefix,
    lookups.admin_token_by_prefix,
    lookups.session_by_id,
)


def public_methods() -> set[str]:
    found = {f"lookups.{function.__name__}" for function in LOOKUP_FUNCTIONS}
    for cls in REPOSITORY_CLASSES:
        found |= {
            f"{cls.__name__}.{name}"
            for name, member in inspect.getmembers(cls, inspect.iscoroutinefunction)
            if not name.startswith("_")
        }
    return found


@pytest.fixture(scope="module", autouse=True)
def count_calls() -> Iterator[None]:
    """Wrap every public method so that the last test can see which ones ran."""

    def counted[**P, T](label: str, method: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
            CALLED.add(label)
            return await method(*args, **kwargs)

        return wrapper

    with pytest.MonkeyPatch.context() as patch:
        for cls in REPOSITORY_CLASSES:
            for name, member in inspect.getmembers(cls, inspect.iscoroutinefunction):
                if not name.startswith("_"):
                    patch.setattr(cls, name, counted(f"{cls.__name__}.{name}", member))
        for function in LOOKUP_FUNCTIONS:
            patch.setattr(
                lookups, function.__name__, counted(f"lookups.{function.__name__}", function)
            )
        yield


@pytest.fixture
async def store(databases: Databases) -> AsyncIterator[AsyncEngine]:
    """A migrated database that holds two organisations, behind the guard."""
    plain = await databases.create(template="migrated")
    async with plain.begin() as connection:
        # The rule of one organisation per installation would hide what these tests look for.
        await connection.execute(
            text("ALTER TABLE organizations DROP CONSTRAINT uq_organizations_singleton")
        )
    await plain.dispose()
    engine = connect(plain.url.render_as_string(hide_password=False))

    def record(
        connection: Connection,
        statement: object,
        multiparams: Sequence[Mapping[str, object]],
        params: Mapping[str, object],
        execution_options: Mapping[str, object],
    ) -> None:
        assert isinstance(statement, ClauseElement)
        options = {**connection.get_execution_options(), **execution_options}
        org, lookup = options.get(guard.ORG_OPTION), options.get(guard.LOOKUP_OPTION)
        SENT.append(
            Sent(
                statement,
                list(multiparams) or [params],
                org if isinstance(org, uuid.UUID) else None,
                lookup if isinstance(lookup, str) else None,
            )
        )

    # Listeners run in the order they were added, so only what the guard let through arrives.
    event.listen(engine.sync_engine, "before_execute", record)
    yield engine
    await engine.dispose()


@dataclasses.dataclass(frozen=True)
class Org:
    """One of everything, in one organisation."""

    id: uuid.UUID
    user: records.User
    team: records.Team
    project: records.Project
    api_key: records.ApiKey
    admin_token: records.AdminToken
    credential: records.Credential
    provider: records.Provider
    deployment: records.Deployment
    route: records.Route
    policy: records.Policy
    rate_limit: records.RateLimit
    budget: records.Budget


def new_id() -> uuid.UUID:
    return uuid.uuid4()


def prefix() -> str:
    return secrets.token_hex(4)


async def populate(engine: AsyncEngine, slug: str) -> Org:
    org = new_id()
    async with engine.begin() as connection:
        scope = OrgScope(connection, org)
        await scope.organization.add(records.Organization(id=org, name=slug.title(), slug=slug))
        user = await scope.users.add(
            records.User(id=new_id(), email=f"ann@{slug}.example", name="Ann")
        )
        team = await scope.teams.add(records.Team(id=new_id(), name="search"))
        await scope.memberships.add(
            records.Membership(team_id=team.id, user_id=user.id, role="member")
        )
        project = await scope.projects.add(
            records.Project(id=new_id(), team_id=team.id, name="app")
        )
        api_key = await scope.api_keys.add(
            records.ApiKey(
                id=new_id(),
                project_id=project.id,
                name="app",
                prefix=prefix(),
                secret_hmac=secrets.token_bytes(32),
                created_by=user.id,
                scopes=["chat"],
                ip_allowlist=[ip_network("192.0.2.0/24")],
            )
        )
        admin_token = await scope.admin_tokens.add(
            records.AdminToken(
                id=new_id(),
                name="ci",
                prefix=prefix(),
                secret_hmac=secrets.token_bytes(32),
                role="org_admin",
            )
        )
        credential = await scope.credentials.add(
            records.Credential(
                id=new_id(),
                name="openai",
                ciphertext=secrets.token_bytes(40),
                wrapped_dek=secrets.token_bytes(61),
                kek_id="test",
            )
        )
        provider = await scope.providers.add(
            records.Provider(id=new_id(), name="openai", type="openai", credential_id=credential.id)
        )
        deployment = await scope.deployments.add(
            records.Deployment(
                id=new_id(),
                name="large",
                provider_id=provider.id,
                upstream_model="large-model",
                capabilities=["chat", "tools"],
                max_output_tokens=1_000,
                price_input_per_mtok=2_000_000,
                price_output_per_mtok=8_000_000,
                price_long_context={"above_input_tokens": 272_000, "pricing": None},
            )
        )
        route = await scope.routes.add(records.Route(id=new_id(), name="chat"))
        await scope.route_targets.replace(
            route.id,
            [records.RouteTarget(route_id=route.id, deployment_id=deployment.id, position=0)],
        )
        policy = await scope.policies.add(records.Policy(id=new_id(), name="pii", plugin="pii"))
        await scope.policy_bindings.replace(
            policy.id,
            [records.PolicyBinding(policy_id=policy.id, scope_type="team", scope_id=team.id)],
        )
        rate_limit = await scope.rate_limits.add(
            records.RateLimit(
                id=new_id(), name="org", scope_type="org", scope_id=org, requests_per_minute=60
            )
        )
        budget = await scope.budgets.add(
            records.Budget(
                id=new_id(),
                name="search",
                scope_type="team",
                scope_id=team.id,
                period="month",
                limit_micros=2_500_000_000,
            )
        )
        await scope.audit_log.add(
            records.AuditEvent(
                id=new_id(),
                actor_type="user",
                actor_id=user.id,
                action="create",
                target_type="team",
                target_id=str(team.id),
                after={"name": "search"},
                ip=ip_address("192.0.2.7"),
            )
        )
    return Org(
        org,
        user,
        team,
        project,
        api_key,
        admin_token,
        credential,
        provider,
        deployment,
        route,
        policy,
        rate_limit,
        budget,
    )


@pytest.fixture
async def orgs(store: AsyncEngine) -> tuple[Org, Org]:
    return await populate(store, "ours"), await populate(store, "theirs")


# Each repository with an id, the field of `Org` that holds its row, and a change to make.
TABLES: Final = {
    "users": ("user", {"name": "Bo"}),
    "teams": ("team", {"display_name": "Search"}),
    "projects": ("project", {"body_logging": "metadata"}),
    "api_keys": ("api_key", {"revoked_at": datetime(2026, 12, 22, tzinfo=UTC)}),
    "admin_tokens": ("admin_token", {"name": "deploy"}),
    "credentials": ("credential", {"kek_id": "next"}),
    "providers": ("provider", {"base_url": "https://llm.example"}),
    "deployments": ("deployment", {"enabled": False, "price_service_tiers": {"flex": {}}}),
    "routes": ("route", {"strategy": "weighted"}),
    "policies": ("policy", {"run_order": 5}),
    "rate_limits": ("rate_limit", {"requests_per_minute": 61}),
    "budgets": ("budget", {"limit_micros": 1}),
}


def repository(scope: OrgScope, name: str) -> Repository[records.Changes]:
    found: Repository[records.Changes] = getattr(scope, name)
    assert isinstance(found, Repository)
    return found


@pytest.mark.parametrize(("name", "change"), [(n, c) for n, (_, c) in TABLES.items()], ids=TABLES)
async def test_each_repository_reads_and_changes_only_its_organisation(
    store: AsyncEngine, orgs: tuple[Org, Org], name: str, change: dict[str, object]
) -> None:
    ours, theirs = orgs
    field = TABLES[name][0]
    mine: records.Changes = getattr(ours, field)
    their_row: records.Changes = getattr(theirs, field)
    row_id: uuid.UUID = getattr(mine, "id")  # noqa: B009
    their_id: uuid.UUID = getattr(their_row, "id")  # noqa: B009
    async with store.begin() as connection:
        rows = repository(OrgScope(connection, ours.id), name)
        assert await rows.get(row_id) == mine
        assert await rows.get(their_id) is None
        assert await rows.list() == [mine]

        changed = await rows.update(row_id, change, expected_version=mine.version)
        for column, value in change.items():
            assert getattr(changed, column) == value
        assert changed.version == 2
        with pytest.raises(VersionConflictError):
            await rows.update(row_id, change, expected_version=1)
        for missing in (their_id, new_id()):
            with pytest.raises(NotFoundError):
                await rows.update(missing, change)
            with pytest.raises(NotFoundError):
                await rows.delete(missing)
    async with store.connect() as connection:
        assert await repository(OrgScope(connection, theirs.id), name).get(their_id) == their_row


async def test_pages_and_filters(store: AsyncEngine, orgs: tuple[Org, Org]) -> None:
    ours, _ = orgs
    async with store.begin() as connection:
        teams = OrgScope(connection, ours.id).teams
        for name in ("a", "b", "c", "d"):
            await teams.add(records.Team(id=new_id(), name=name))
        everything = await teams.list()
        assert len(everything) == 5
        assert [team.id for team in everything] == sorted(team.id for team in everything)
        first = await teams.list(limit=2)
        second = await teams.list(after=first[-1].id, limit=2)
        assert first + second == everything[:4]
        assert await teams.list(where={"name": "c"}) == [everything_named(everything, "c")]
        b, d = everything_named(everything, "b"), everything_named(everything, "d")
        in_id_order = sorted([b, d], key=lambda team: team.id)
        assert await teams.list(among={"name": ["b", "d", "z"]}) == in_id_order
        assert await teams.list(among={"id": []}) == []
        with pytest.raises(ValueError, match="limit"):
            await teams.list(limit=0)
        with pytest.raises(ValueError, match="limit"):
            await teams.list(limit=repositories.MAX_PAGE + 1)


def everything_named(teams: list[records.Team], name: str) -> records.Team:
    return next(team for team in teams if team.name == name)


async def test_delete_with_and_without_a_version(store: AsyncEngine, orgs: tuple[Org, Org]) -> None:
    ours, _ = orgs
    async with store.begin() as connection:
        teams = OrgScope(connection, ours.id).teams
        one = await teams.add(records.Team(id=new_id(), name="one"))
        two = await teams.add(records.Team(id=new_id(), name="two"))
        with pytest.raises(VersionConflictError):
            await teams.delete(one.id, expected_version=7)
        await teams.delete(one.id, expected_version=1)
        await teams.delete(two.id)
        assert await teams.get(one.id) is None
        assert await teams.get(two.id) is None


async def test_what_cannot_be_changed(store: AsyncEngine, orgs: tuple[Org, Org]) -> None:
    ours, theirs = orgs
    async with store.begin() as connection:
        scope = OrgScope(connection, ours.id)
        for column in ("id", "org_id", "version", "created_at", "nonsense"):
            with pytest.raises(ValueError, match="cannot be changed"):
                await scope.teams.update(ours.team.id, {column: None})
        with pytest.raises(ValueError, match="cannot be changed"):
            await scope.organization.update({"singleton": False})
        with pytest.raises(ValueError, match="only create its own"):
            await scope.organization.add(records.Organization(id=theirs.id, name="X", slug="x"))


async def test_the_organisation(store: AsyncEngine, orgs: tuple[Org, Org]) -> None:
    ours, _ = orgs
    async with store.begin() as connection:
        organization = OrgScope(connection, ours.id).organization
        found = await organization.get()
        assert found is not None
        assert found.slug == "ours"
        renamed = await organization.update({"name": "Ours"}, expected_version=found.version)
        assert (renamed.name, renamed.version) == ("Ours", 2)
        with pytest.raises(VersionConflictError):
            await organization.update({"name": "Again"}, expected_version=1)
        nobody = OrgScope(connection, new_id()).organization
        assert await nobody.get() is None
        with pytest.raises(NotFoundError):
            await nobody.update({"name": "Nobody"})


async def test_the_organisation_lock(store: AsyncEngine, orgs: tuple[Org, Org]) -> None:
    """Two holders wait for each other, while other changes to the organisation go on."""
    ours, _ = orgs
    async with store.connect() as holder, store.connect() as waiter:
        held = await holder.begin()
        await OrgScope(holder, ours.id).organization.lock()
        async with store.begin() as other:
            scope = OrgScope(other, ours.id)
            await scope.api_keys.update(ours.api_key.id, {"revoked_at": datetime.now(UTC)})
            await scope.audit_log.add(  # Refers to the organisation, so takes FOR KEY SHARE.
                records.AuditEvent(
                    id=new_id(),
                    actor_type="system",
                    actor_id=None,
                    action="revoke key",
                    target_type="key",
                    target_id=str(ours.api_key.id),
                )
            )
        taken = anyio.Event()

        async def take() -> None:
            async with waiter.begin():
                await OrgScope(waiter, ours.id).organization.lock()
                taken.set()

        async with anyio.create_task_group() as group:
            group.start_soon(take)
            await anyio.sleep(0.3)
            assert not taken.is_set()
            await held.commit()
            with anyio.fail_after(5):
                await taken.wait()
    async with store.begin() as connection:
        with pytest.raises(NotFoundError):
            await OrgScope(connection, new_id()).organization.lock()


async def test_memberships(store: AsyncEngine, orgs: tuple[Org, Org]) -> None:
    ours, theirs = orgs
    async with store.begin() as connection:
        memberships = OrgScope(connection, ours.id).memberships
        member = await memberships.get(ours.team.id, ours.user.id)
        assert member is not None
        assert member.role == "member"
        assert await memberships.get(theirs.team.id, theirs.user.id) is None
        assert await memberships.list() == [member]
        assert await memberships.list(team_id=ours.team.id, user_id=ours.user.id) == [member]
        assert await memberships.list(team_id=theirs.team.id) == []
        users = OrgScope(connection, ours.id).users
        assert [user.id for user in await users.in_team(ours.team.id)] == [ours.user.id]
        assert await users.in_team(theirs.team.id) == []

        admin = await memberships.set_role(ours.team.id, ours.user.id, "admin", expected_version=1)
        assert (admin.role, admin.version) == ("admin", 2)
        with pytest.raises(VersionConflictError):
            await memberships.set_role(ours.team.id, ours.user.id, "viewer", expected_version=1)
        with pytest.raises(NotFoundError):
            await memberships.set_role(theirs.team.id, theirs.user.id, "admin")
        with pytest.raises(NotFoundError):
            await memberships.remove(theirs.team.id, theirs.user.id)
        await memberships.remove(ours.team.id, ours.user.id)
        assert await memberships.list() == []


async def test_keys_of_teams(store: AsyncEngine, orgs: tuple[Org, Org]) -> None:
    ours, theirs = orgs
    async with store.begin() as connection:
        keys = OrgScope(connection, ours.id).api_keys
        assert await keys.in_teams([ours.team.id]) == [ours.api_key]
        assert await keys.in_teams([ours.team.id], after=ours.api_key.id) == []
        assert await keys.in_teams([theirs.team.id]) == []
        assert await keys.in_teams([]) == []


async def test_controls_of_teams(store: AsyncEngine, orgs: tuple[Org, Org]) -> None:
    ours, theirs = orgs
    async with store.begin() as connection:
        scope = OrgScope(connection, ours.id)
        # The org-wide rate limit belongs to no team; the budget is on our team.
        assert await scope.rate_limits.of_teams([ours.team.id]) == []
        assert await scope.budgets.of_teams([ours.team.id]) == [ours.budget]
        assert await scope.budgets.of_teams([theirs.team.id]) == []
        on_project = await scope.rate_limits.add(
            records.RateLimit(
                id=new_id(),
                name="project",
                scope_type="project",
                scope_id=ours.project.id,
                max_concurrent=2,
            )
        )
        on_key = await scope.budgets.add(
            records.Budget(
                id=new_id(),
                name="key",
                scope_type="key",
                scope_id=ours.api_key.id,
                period="day",
                limit_micros=1,
            )
        )
        assert await scope.rate_limits.of_teams([ours.team.id]) == [on_project]
        both = await scope.budgets.of_teams([ours.team.id])
        assert both == sorted([ours.budget, on_key], key=lambda budget: budget.id)
        assert await scope.budgets.of_teams([ours.team.id], after=both[-1].id) == []

        assert await scope.scopes.in_use("team", ours.team.id)  # A binding and a budget.
        assert await scope.scopes.in_use("org", ours.id)
        assert await scope.scopes.in_use("project", ours.project.id)
        assert not await scope.scopes.in_use("route", ours.route.id)
        assert not await scope.scopes.in_use("team", theirs.team.id)


async def test_lists_inside_a_parent(store: AsyncEngine, orgs: tuple[Org, Org]) -> None:
    ours, theirs = orgs
    async with store.begin() as connection:
        scope = OrgScope(connection, ours.id)
        targets = await scope.route_targets.list(ours.route.id)
        assert [target.deployment_id for target in targets] == [ours.deployment.id]
        assert await scope.route_targets.list(theirs.route.id) == []
        second = await scope.deployments.add(
            dataclasses.replace(ours.deployment, id=new_id(), name="small", version=None)
        )
        replaced = [
            records.RouteTarget(route_id=ours.route.id, deployment_id=second.id, position=0),
            records.RouteTarget(
                route_id=ours.route.id, deployment_id=ours.deployment.id, position=1, priority=2
            ),
        ]
        await scope.route_targets.replace(ours.route.id, replaced)
        assert await scope.route_targets.list(ours.route.id) == replaced
        with pytest.raises(ValueError, match="route_id"):
            await scope.route_targets.replace(theirs.route.id, replaced)

        bindings = await scope.policy_bindings.list(ours.policy.id)
        assert [binding.scope_id for binding in bindings] == [ours.team.id]
        await scope.policy_bindings.replace(ours.policy.id, [])
        assert await scope.policy_bindings.list(ours.policy.id) == []
    async with store.connect() as connection:
        theirs_still = await OrgScope(connection, theirs.id).route_targets.list(theirs.route.id)
        assert len(theirs_still) == 1


async def test_the_audit_log(store: AsyncEngine, orgs: tuple[Org, Org]) -> None:
    ours, _ = orgs
    async with store.begin() as connection:
        log = OrgScope(connection, ours.id).audit_log
        [event_] = await log.list()
        assert (event_.action, event_.ip, event_.after) == (
            "create",
            ip_address("192.0.2.7"),
            {"name": "search"},
        )
        assert event_.at is not None
        assert await log.list(after=event_.id) == []
        with pytest.raises(ValueError, match="limit"):
            await log.list(limit=0)
    assert not hasattr(repositories.AuditLog, "update")
    assert not hasattr(repositories.AuditLog, "delete")


async def test_lookups_before_the_organisation_is_known(
    store: AsyncEngine, orgs: tuple[Org, Org]
) -> None:
    ours, theirs = orgs
    async with store.connect() as connection:
        assert await lookups.user_by_email(connection, "ANN@ours.example") == (ours.id, ours.user)
        assert await lookups.api_key_by_prefix(connection, theirs.api_key.prefix) == (
            theirs.id,
            theirs.api_key,
        )
        assert await lookups.admin_token_by_prefix(connection, ours.admin_token.prefix) == (
            ours.id,
            ours.admin_token,
        )
        assert await lookups.user_by_email(connection, "nobody@ours.example") is None
        assert await lookups.api_key_by_prefix(connection, "00000000") is None
        assert await lookups.admin_token_by_prefix(connection, "00000000") is None
    async with store.begin() as connection:
        session = await OrgScope(connection, theirs.id).sessions.add(a_session(theirs.user.id))
    async with store.connect() as connection:
        assert await lookups.session_by_id(connection, session.id) == (theirs.id, session)
        assert await lookups.session_by_id(connection, new_id()) is None
        assert await lookups.the_organization(connection) == min(ours.id, theirs.id)
    used = {sent.lookup for sent in SENT if sent.lookup is not None}
    assert used == guard.LOOKUPS


def a_session(user_id: uuid.UUID, *, hours: int = 8) -> records.Session:
    return records.Session(
        id=new_id(),
        user_id=user_id,
        secret_hmac=secrets.token_bytes(32),
        csrf_hmac=secrets.token_bytes(32),
        expires_at=datetime.now(UTC) + timedelta(hours=hours),
    )


DELAYS = repositories.Delays(
    free=2,
    first=timedelta(seconds=10),
    longest=timedelta(seconds=25),
    forget_after=timedelta(days=1),
)


async def test_failed_sign_ins_wait_longer_and_longer(
    store: AsyncEngine, orgs: tuple[Org, Org]
) -> None:
    ours, theirs = orgs
    key, other = secrets.token_bytes(32), secrets.token_bytes(32)
    table = schema.sign_in_attempts
    async with store.begin() as connection:
        attempts = OrgScope(connection, ours.id).sign_in_attempts

        async def wait_after_next() -> timedelta:
            assert await attempts.reserve(key, DELAYS) is None
            statement = select(table.c.next_attempt_at - func.clock_timestamp()).where(
                table.c.org_id == ours.id, table.c.key_hmac == key
            )
            rows = await connection.execute(
                statement, execution_options={guard.ORG_OPTION: ours.id}
            )
            waited = timedelta(seconds=round(rows.scalar_one().total_seconds()))
            # Let the next attempt go ahead at once, as if the wait had passed.
            await connection.execute(
                update(table)
                .where(table.c.org_id == ours.id, table.c.key_hmac == key)
                .values(next_attempt_at=func.now()),
                execution_options={guard.ORG_OPTION: ours.id},
            )
            return waited

        waits = [await wait_after_next() for _ in range(5)]
        assert waits == [timedelta(seconds=n) for n in (0, 0, 10, 20, 25)]

        # A key that must wait is refused, and not counted.
        assert await attempts.reserve(other, DELAYS) is None
        assert await attempts.reserve(other, DELAYS) is None
        assert await attempts.reserve(other, DELAYS) is None
        wait = await attempts.reserve(other, DELAYS)
        assert wait is not None
        assert timedelta(seconds=9) < wait <= timedelta(seconds=10)
        counted = select(table.c.failures).where(
            table.c.org_id == ours.id, table.c.key_hmac == other
        )
        rows = await connection.execute(counted, execution_options={guard.ORG_OPTION: ours.id})
        assert rows.scalar_one() == 3

        await attempts.take_back(other)
        rows = await connection.execute(counted, execution_options={guard.ORG_OPTION: ours.id})
        assert rows.scalar_one() == 2
        await attempts.forget(other)
        assert await attempts.reserve(other, DELAYS) is None

        # Another organisation's counts are its own.
        assert await OrgScope(connection, theirs.id).sign_in_attempts.reserve(key, DELAYS) is None

        await connection.execute(
            update(table)
            .where(table.c.org_id == ours.id)
            .values(updated_at=func.now() - timedelta(days=2)),
            execution_options={guard.ORG_OPTION: ours.id},
        )
        await attempts.forget_old(DELAYS)
        left = select(func.count()).select_from(table).where(table.c.org_id == ours.id)
        rows = await connection.execute(left, execution_options={guard.ORG_OPTION: ours.id})
        assert rows.scalar_one() == 0

        newer = secrets.token_hex(8)
        users = OrgScope(connection, ours.id).users
        await users.signed_in(ours.user.id, password_hash=newer)
        after = await users.get(ours.user.id)
        assert after is not None
        assert after.password_hash == newer
        await users.signed_in(ours.user.id)
        with pytest.raises(NotFoundError):
            await users.signed_in(theirs.user.id, password_hash=newer)


@pytest.mark.parametrize(
    "delays",
    [
        # The defaults for an email and address, and for an address alone.
        repositories.Delays(
            free=5,
            first=timedelta(seconds=1),
            longest=timedelta(minutes=15),
            forget_after=timedelta(days=1),
        ),
        repositories.Delays(
            free=100,
            first=timedelta(seconds=1),
            longest=timedelta(minutes=15),
            forget_after=timedelta(days=1),
        ),
        # The extremes the settings allow.
        repositories.Delays(
            free=1,
            first=timedelta(seconds=1),
            longest=timedelta(days=1),
            forget_after=timedelta(days=1),
        ),
        repositories.Delays(
            free=1,
            first=timedelta(days=1),
            longest=timedelta(days=1),
            forget_after=timedelta(days=1),
        ),
    ],
    ids=["pair", "address", "shortest first", "longest first"],
)
async def test_any_number_of_failures_waits_the_longest(
    store: AsyncEngine, orgs: tuple[Org, Org], delays: repositories.Delays
) -> None:
    ours, _ = orgs
    table = schema.sign_in_attempts
    async with store.begin() as connection:
        attempts = OrgScope(connection, ours.id).sign_in_attempts
        for failures in (delays.free + delays.doublings, delays.free + 50, 1_100, 2_000_000_000):
            key = secrets.token_bytes(32)
            assert await attempts.reserve(key, delays) is None
            await connection.execute(
                update(table)
                .where(table.c.org_id == ours.id, table.c.key_hmac == key)
                .values(failures=failures, next_attempt_at=func.now()),
                execution_options={guard.ORG_OPTION: ours.id},
            )
            assert await attempts.reserve(key, delays) is None
            wait = await attempts.reserve(key, delays)
            assert wait is not None
            assert delays.longest - timedelta(seconds=5) < wait <= delays.longest, failures


def test_waits_are_bounded() -> None:
    day = timedelta(days=1)
    for first, longest in ((timedelta(0), day), (day, timedelta(hours=1)), (day, 2 * day)):
        with pytest.raises(ValueError, match="waits must be"):
            repositories.Delays(free=1, first=first, longest=longest, forget_after=day)


async def test_config_versions_only_go_up(store: AsyncEngine, orgs: tuple[Org, Org]) -> None:
    ours, theirs = orgs
    one, two = secrets.token_bytes(32), secrets.token_bytes(32)
    async with store.begin() as connection:
        versions = OrgScope(connection, ours.id).config_versions
        assert await versions.latest() is None
        assert await versions.record(one) == 1
        assert await versions.record(one) == 1
        assert await versions.record(two) == 2
        # Back to an earlier config: still a new version, so a gateway takes it.
        assert await versions.record(one) == 3
        assert await versions.latest() == (3, one)
        # Each organisation counts its own.
        assert await OrgScope(connection, theirs.id).config_versions.record(two) == 1

        # Another control plane takes the next number between reading and writing.
        real_latest = versions.latest
        calls = 0

        async def stale() -> tuple[int, bytes] | None:
            nonlocal calls
            calls += 1
            found = await real_latest()
            if calls == 1:
                await connection.execute(
                    schema.config_versions.insert(),
                    [{"org_id": ours.id, "version": 4, "snapshot_sha256": two}],
                    execution_options={guard.ORG_OPTION: ours.id},
                )
            return found

        versions.latest = stale  # type: ignore[method-assign]
        assert await versions.record(secrets.token_bytes(32)) == 5
        versions.latest = real_latest  # type: ignore[method-assign]
        with pytest.raises(repositories.VersionConflictError):
            await versions.record(secrets.token_bytes(32), attempts=0)
        for org in (ours.id, theirs.id):
            await connection.execute(
                delete(schema.config_versions).where(schema.config_versions.c.org_id == org),
                execution_options={guard.ORG_OPTION: org},
            )


async def test_the_ledger_tells_recent_periods(store: AsyncEngine, orgs: tuple[Org, Org]) -> None:
    ours, theirs = orgs
    start = datetime(2027, 1, 1, tzinfo=UTC)
    earlier = start - timedelta(days=1)
    async with store.begin() as connection:
        for org, spent in ((ours, 5), (theirs, 7)):
            await connection.execute(
                schema.budget_ledger.insert(),
                [
                    {
                        "org_id": org.id,
                        "budget_id": org.budget.id,
                        "period_start": period,
                        "spent_micros": spent,
                    }
                    for period in (earlier, start)
                ],
                execution_options={guard.ORG_OPTION: org.id},
            )
        ledger = OrgScope(connection, ours.id).budget_ledger
        assert await ledger.since(start) == [
            records.SettledBudget(budget_id=ours.budget.id, period_start=start, spent_micros=5)
        ]
        assert [one.period_start for one in await ledger.since(earlier)] == [earlier, start]
        for org in orgs:
            await connection.execute(
                delete(schema.budget_ledger).where(schema.budget_ledger.c.org_id == org.id),
                execution_options={guard.ORG_OPTION: org.id},
            )


async def test_attempts_at_the_same_time_are_all_counted(
    store: AsyncEngine, orgs: tuple[Org, Org]
) -> None:
    ours, _ = orgs
    key = secrets.token_bytes(32)
    delays = repositories.Delays(
        free=3,
        first=timedelta(minutes=1),
        longest=timedelta(minutes=5),
        forget_after=timedelta(days=1),
    )

    async def attempt() -> bool:
        async with store.begin() as connection:
            allowed = await OrgScope(connection, ours.id).sign_in_attempts.reserve(key, delays)
            # Hold the row as a password check would.
            await anyio.sleep(0.05)
            return allowed is None

    results: list[bool] = []

    async def run() -> None:
        results.append(await attempt())

    async with anyio.create_task_group() as group:
        for _ in range(10):
            group.start_soon(run)
    # Three go ahead without waiting, the fourth sets a wait, and the other six are refused.
    assert results.count(True) == 4
    async with store.begin() as connection:
        table = schema.sign_in_attempts
        rows = await connection.execute(
            select(table.c.failures).where(table.c.org_id == ours.id, table.c.key_hmac == key),
            execution_options={guard.ORG_OPTION: ours.id},
        )
        assert rows.scalar_one() == 4
        await connection.execute(
            delete(table).where(table.c.org_id == ours.id),
            execution_options={guard.ORG_OPTION: ours.id},
        )


async def test_sessions_end(store: AsyncEngine, orgs: tuple[Org, Org]) -> None:
    ours, theirs = orgs
    idle = timedelta(hours=1)
    async with store.begin() as connection:
        sessions = OrgScope(connection, ours.id).sessions
        first = await sessions.add(a_session(ours.user.id))
        second = await sessions.add(a_session(ours.user.id))
        expired = await sessions.add(a_session(ours.user.id, hours=-1))
        theirs_ = await OrgScope(connection, theirs.id).sessions.add(a_session(theirs.user.id))

        seen = await sessions.seen(first.id, idle=idle)
        assert seen is not None
        assert seen.last_seen_at is not None
        assert await sessions.seen(expired.id, idle=idle) is None
        assert await sessions.seen(theirs_.id, idle=idle) is None
        assert await sessions.seen(first.id, idle=timedelta(0)) is None

        await sessions.end(first.id)
        assert await sessions.seen(first.id, idle=idle) is None
        await sessions.end_all(ours.user.id)
        assert await sessions.seen(second.id, idle=idle) is None
        assert await OrgScope(connection, theirs.id).sessions.seen(theirs_.id, idle=idle)


async def test_a_repository_without_its_filter_is_stopped(
    store: AsyncEngine, orgs: tuple[Org, Org], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The filter removed from real code, end to end: Postgres never sees the statement."""
    ours, _ = orgs
    monkeypatch.setattr(repositories._Scoped, "_in_org", lambda _self, _table: true())
    async with store.connect() as connection:
        scope = OrgScope(connection, ours.id)
        with pytest.raises(guard.UnscopedStatementError, match="without `org_id = org`"):
            await scope.teams.list()
        with pytest.raises(guard.UnscopedStatementError):
            await scope.memberships.list()


async def test_a_connection_without_an_organisation_is_stopped(
    store: AsyncEngine, orgs: tuple[Org, Org]
) -> None:
    async with store.connect() as connection:
        with pytest.raises(guard.UnscopedStatementError, match="serves no organisation"):
            await connection.execute(select(schema.teams))
        with pytest.raises(guard.UnscopedStatementError):
            await connection.execute(text("SELECT * FROM teams"))


def test_records_match_their_tables() -> None:
    tables = {
        records.Organization: schema.organizations,
        records.User: schema.users,
        records.Team: schema.teams,
        records.Membership: schema.memberships,
        records.Project: schema.projects,
        records.ApiKey: schema.api_keys,
        records.AdminToken: schema.admin_tokens,
        records.Credential: schema.credentials,
        records.Provider: schema.providers,
        records.Deployment: schema.deployments,
        records.Route: schema.routes,
        records.RouteTarget: schema.route_targets,
        records.Policy: schema.policies,
        records.PolicyBinding: schema.policy_bindings,
        records.RateLimit: schema.rate_limits,
        records.Budget: schema.budgets,
        records.AuditEvent: schema.audit_events,
        records.Session: schema.sessions,
    }
    for record, table in tables.items():
        columns = {column.name for column in table.c} - {schema.ORG_COLUMN}
        assert {field.name for field in dataclasses.fields(record)} == columns, table.name


# These two must stay last: they look at what every test above sent.


def without_org_filter(sent: Sent) -> list[tuple[ClauseElement, list[Mapping[str, object]]]]:
    """Each way to remove one organisation filter from a statement that was sent."""
    if isinstance(sent.statement, Insert):
        table = sent.statement.table
        column = "id" if table is schema.organizations else schema.ORG_COLUMN
        rows: list[Mapping[str, object]] = [{**row, column: new_id()} for row in sent.rows]
        return [(sent.statement, rows)]
    filters = [
        element
        for element in visitors.iterate(sent.statement)
        if isinstance(element, BinaryExpression)
        and any(
            isinstance(side, ColumnClause) and side.name in (schema.ORG_COLUMN, "id")
            for side in (element.left, element.right)
        )
        and any(
            isinstance(side, BindParameter) and side.effective_value == sent.org
            for side in (element.left, element.right)
        )
    ]
    return [(replaced(sent.statement, found), sent.rows) for found in filters]


def replaced(statement: ClauseElement, condition: ClauseElement) -> ClauseElement:
    """A copy of `statement` in which `condition` is always true."""

    def replace(element: ExternallyTraversible, **_: object) -> ClauseElement | None:
        return true() if element is condition else None

    copy = visitors.replacement_traverse(statement, {}, replace)
    assert isinstance(copy, ClauseElement)
    return copy


def test_removing_any_organisation_filter_is_refused() -> None:
    scoped = [sent for sent in SENT if sent.org is not None]
    assert len(scoped) > 100, "the tests above should have sent many statements"
    for sent in scoped:
        variants = without_org_filter(sent)
        assert variants, f"no organisation filter found in {sent.statement}"
        for statement, rows in variants:
            with pytest.raises(guard.UnscopedStatementError):
                guard.check(statement, rows, org=sent.org)


def test_every_public_method_was_called() -> None:
    assert public_methods() - CALLED == set()
