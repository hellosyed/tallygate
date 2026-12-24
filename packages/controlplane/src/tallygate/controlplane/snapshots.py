"""Compiling the store into the config the gateway serves from (ADR 0021)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from tallygate.config.documents import (
    BudgetSpec,
    DeploymentSpec,
    PolicySpec,
    ProviderSpec,
    RateLimitSpec,
    RouteSpec,
)
from tallygate.config.snapshot import (
    Entry,
    SnapshotConfig,
    SnapshotCredential,
    SnapshotKey,
    in_order,
)
from tallygate.controlplane.limits import budget_of, rate_limit_of
from tallygate.controlplane.providers import deployment_of, provider_of
from tallygate.controlplane.routes import policy_of, route_of
from tallygate.controlplane.scopes import describe

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from uuid import UUID

    from tallygate.config.types import ConfigModel
    from tallygate.store import records
    from tallygate.store.repositories import OrgScope

PAGE = 500


class _HasId(Protocol):
    @property
    def id(self) -> UUID: ...


class _ListPage[Row](Protocol):
    def __call__(self, *, after: UUID | None, limit: int) -> Awaitable[list[Row]]: ...


async def every[Row: _HasId](list_page: _ListPage[Row]) -> list[Row]:
    """Every row, a page at a time."""
    rows: list[Row] = []
    while True:
        page = await list_page(after=rows[-1].id if rows else None, limit=PAGE)
        rows += page
        if len(page) < PAGE:
            return rows


async def compile_config(scope: OrgScope) -> SnapshotConfig:
    """The organisation's config as the gateway needs it.

    Run it in one `REPEATABLE READ` transaction, so that it sees one state of the store.
    """
    teams = {row.id: row for row in await every(scope.teams.list)}
    projects = {row.id: row for row in await every(scope.projects.list)}
    credentials = await every(scope.credentials.list)
    providers = await every(scope.providers.list)
    deployments = await every(scope.deployments.list)
    keys = await every(scope.api_keys.list)
    rate_limits = await every(scope.rate_limits.list)
    budgets = await every(scope.budgets.list)

    credential_names = {row.id: row.name for row in credentials}
    provider_names = {row.id: row.name for row in providers}
    route_rows = await every(scope.routes.list)
    route_names = {row.id: row.name for row in route_rows}
    scopes = await describe(
        scope,
        [(row.scope_type, row.scope_id) for row in rate_limits]
        + [(row.scope_type, row.scope_id) for row in budgets],
    )
    by_id = {row.id: row for row in keys}
    return SnapshotConfig(
        org=scope.org,
        keys=in_order(_key(row, by_id, projects, teams) for row in keys if row.revoked_at is None),
        credentials=in_order(
            SnapshotCredential(
                id=row.id,
                name=row.name,
                kek_id=row.kek_id,
                wrapped_dek=row.wrapped_dek.hex(),
                ciphertext=row.ciphertext.hex(),
            )
            for row in credentials
        ),
        providers=in_order(
            _entry(
                Entry[ProviderSpec],
                row,
                provider_of(
                    row, None if row.credential_id is None else credential_names[row.credential_id]
                ).spec,
            )
            for row in providers
        ),
        deployments=in_order(
            _entry(
                Entry[DeploymentSpec], row, deployment_of(row, provider_names[row.provider_id]).spec
            )
            for row in deployments
        ),
        routes=in_order(
            [_entry(Entry[RouteSpec], row, (await route_of(scope, row)).spec) for row in route_rows]
        ),
        policies=in_order(
            [
                _entry(Entry[PolicySpec], row, (await policy_of(scope, row)).spec)
                for row in await every(scope.policies.list)
            ]
        ),
        rate_limits=in_order(
            _entry(
                Entry[RateLimitSpec],
                row,
                rate_limit_of(
                    row,
                    scopes[row.scope_type, row.scope_id],
                    None if row.route_id is None else route_names[row.route_id],
                ).spec,
            )
            for row in rate_limits
        ),
        budgets=in_order(
            _entry(
                Entry[BudgetSpec], row, budget_of(row, scopes[row.scope_type, row.scope_id]).spec
            )
            for row in budgets
        ),
    )


class _Named(Protocol):
    @property
    def id(self) -> UUID: ...
    @property
    def name(self) -> str: ...


def _entry[Spec: ConfigModel](kind: type[Entry[Spec]], row: _Named, spec: Spec) -> Entry[Spec]:
    return kind(id=row.id, name=row.name, spec=spec)


def _key(
    row: records.ApiKey,
    keys: dict[UUID, records.ApiKey],
    projects: dict[UUID, records.Project],
    teams: dict[UUID, records.Team],
) -> SnapshotKey:
    lineage = [row.prefix]
    seen = {row.id}
    parent = row.rotated_from_id
    while parent is not None and parent not in seen and parent in keys:
        seen.add(parent)
        lineage.append(keys[parent].prefix)
        parent = keys[parent].rotated_from_id
    project = projects[row.project_id]
    return SnapshotKey(
        id=row.id,
        prefix=row.prefix,
        secret_hmac=row.secret_hmac.hex(),
        team=teams[project.team_id].name,
        project=project.name,
        scopes=tuple(sorted(row.scopes)),
        allowed_routes=tuple(sorted(row.allowed_routes)),
        ip_allowlist=tuple(sorted(row.ip_allowlist, key=str)),
        expires_at=row.expires_at,
        lineage=tuple(lineage),
    )
