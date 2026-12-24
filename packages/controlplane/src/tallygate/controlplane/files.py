"""File mode: loading a directory of config documents into the store (ADR 0022).

A load applies the files through the admin API's own rules, in one transaction, as changes by
the system. What the files and the store agree on is left alone, so loading the same files
again changes nothing. Snapshots are then built from the store, as in every mode.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

import anyio
import anyio.to_thread
from pydantic import SecretStr, TypeAdapter, ValidationError
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from tallygate.config import crypto
from tallygate.config.directory import ConfigFiles, ConfigFilesError, read_config_files
from tallygate.config.documents import (
    AlertSink,
    BudgetSpec,
    Credential,
    DeploymentSpec,
    PolicySpec,
    ProjectSpec,
    ProviderSpec,
    RateLimitSpec,
    RouteSpec,
    TeamSpec,
)
from tallygate.controlplane.audit import Audit
from tallygate.controlplane.credentials import Secret, credential_of
from tallygate.controlplane.errors import ApiError
from tallygate.controlplane.keys import key_of
from tallygate.controlplane.limits import (
    budget_columns,
    budget_of,
    rate_limit_columns,
    rate_limit_of,
)
from tallygate.controlplane.projects import project_columns, project_of
from tallygate.controlplane.providers import (
    deployment_columns,
    deployment_of,
    provider_columns,
    provider_of,
)
from tallygate.controlplane.resources import Resource, named
from tallygate.controlplane.routes import (
    policy_columns,
    policy_of,
    refuse_if_counted,
    route_columns,
    route_of,
    set_bindings,
    set_targets,
)
from tallygate.controlplane.scopes import describe_one, refuse_if_in_use, resolve_in
from tallygate.controlplane.snapshots import every
from tallygate.controlplane.teams import team_columns, team_of
from tallygate.store import lookups, records
from tallygate.store.repositories import NotFoundError, OrgScope, Repository

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path
    from uuid import UUID

    from pydantic import BaseModel, JsonValue

    from tallygate.controlplane.context import Services

logger = logging.getLogger(__name__)

PRUNE_SETTING: Final = "TALLYGATE_CONTROLPLANE_CONFIG_PRUNE"

_SECRET: TypeAdapter[SecretStr] = TypeAdapter(Secret)


class LoadError(Exception):
    """The files cannot be applied. The message says what stopped it, and holds no secret."""


def _json(model: BaseModel) -> dict[str, JsonValue]:
    dumped: dict[str, JsonValue] = model.model_dump(mode="json")
    return dumped


def _policy_json(spec: PolicySpec) -> dict[str, JsonValue]:
    """The store keeps a policy's bindings in an order of its own, so their order is not
    compared."""
    dumped = _json(spec)
    bindings = dumped.get("bindings")
    if isinstance(bindings, list):
        dumped["bindings"] = sorted(bindings, key=lambda each: json.dumps(each, sort_keys=True))
    return dumped


@dataclass(frozen=True)
class _Kind[Spec: BaseModel, Row: records.Record]:
    """One kind of document, and how the admin API stores it."""

    kind: str
    """As documents name it: `RateLimit`."""
    noun: str
    """As audit events name it: `rate limit`."""
    record: type[Row]
    repository: Callable[[OrgScope], Repository[Row]]
    rows: Callable[[OrgScope], Awaitable[list[Row]]]
    view: Callable[[OrgScope, Row], Awaitable[Resource[Spec]]]
    """What the admin API shows: the spec to compare, and the audit event's content."""
    columns: Callable[[OrgScope, Services, Spec], Awaitable[dict[str, object]]]
    """The columns, checked as the admin API checks them."""
    then: Callable[[OrgScope, UUID, Spec], Awaitable[None]] | None = None
    """What is stored beside the row: a route's targets, a policy's bindings."""
    scope_type: str | None = None
    """If limits, budgets and policies can apply to it: the type of scope it is."""
    compared: Callable[[Spec], dict[str, JsonValue]] = _json
    """What is compared to tell whether the files change it."""

    @property
    def target(self) -> str:
        return self.noun.replace(" ", "_")


async def _team_view(store: OrgScope, row: records.Team) -> Resource[TeamSpec]:
    del store
    return team_of(row)


async def _team_columns(store: OrgScope, services: Services, spec: TeamSpec) -> dict[str, object]:
    del store, services
    return team_columns(spec)


async def _project_view(store: OrgScope, row: records.Project) -> Resource[ProjectSpec]:
    team = await store.teams.get(row.team_id)
    if team is None:
        raise NotFoundError(f"no teams row {row.team_id}")
    return project_of(row, team.name)


async def _project_columns(
    store: OrgScope, services: Services, spec: ProjectSpec
) -> dict[str, object]:
    del services
    return project_columns(spec, await named(store.teams, spec.team, kind="team"))


async def _provider_view(store: OrgScope, row: records.Provider) -> Resource[ProviderSpec]:
    credential = None
    if row.credential_id is not None:
        found = await store.credentials.get(row.credential_id)
        credential = None if found is None else found.name
    return provider_of(row, credential)


async def _deployment_view(store: OrgScope, row: records.Deployment) -> Resource[DeploymentSpec]:
    found = await store.providers.get(row.provider_id)
    if found is None:
        raise NotFoundError(f"no providers row {row.provider_id}")
    return deployment_of(row, found.name)


async def _deployment_columns(
    store: OrgScope, services: Services, spec: DeploymentSpec
) -> dict[str, object]:
    del services
    return await deployment_columns(store, spec)


async def _route_columns(store: OrgScope, services: Services, spec: RouteSpec) -> dict[str, object]:
    del store, services
    return route_columns(spec)


async def _policy_columns(
    store: OrgScope, services: Services, spec: PolicySpec
) -> dict[str, object]:
    del store, services
    return policy_columns(spec)


async def _bindings(store: OrgScope, policy_id: UUID, spec: PolicySpec) -> None:
    await set_bindings(store, policy_id, spec, lambda scope: resolve_in(store, scope))


async def _rate_limit_view(store: OrgScope, row: records.RateLimit) -> Resource[RateLimitSpec]:
    where = await describe_one(store, row.scope_type, row.scope_id)
    route = None
    if row.route_id is not None:
        found = await store.routes.get(row.route_id)
        route = None if found is None else found.name
    return rate_limit_of(row, where, route)


async def _rate_limit_columns(
    store: OrgScope, services: Services, spec: RateLimitSpec
) -> dict[str, object]:
    del services
    return await rate_limit_columns(store, await resolve_in(store, spec.scope), spec)


async def _budget_view(store: OrgScope, row: records.Budget) -> Resource[BudgetSpec]:
    return budget_of(row, await describe_one(store, row.scope_type, row.scope_id))


async def _budget_columns(
    store: OrgScope, services: Services, spec: BudgetSpec
) -> dict[str, object]:
    del services
    return budget_columns(await resolve_in(store, spec.scope), spec)


_TEAMS = _Kind(
    "Team",
    "team",
    records.Team,
    lambda s: s.teams,
    lambda s: every(s.teams.list),
    _team_view,
    _team_columns,
    scope_type="team",
)
_PROJECTS = _Kind(
    "Project",
    "project",
    records.Project,
    lambda s: s.projects,
    lambda s: every(s.projects.list),
    _project_view,
    _project_columns,
    scope_type="project",
)
_PROVIDERS = _Kind(
    "Provider",
    "provider",
    records.Provider,
    lambda s: s.providers,
    lambda s: every(s.providers.list),
    _provider_view,
    provider_columns,
)
_DEPLOYMENTS = _Kind(
    "Deployment",
    "deployment",
    records.Deployment,
    lambda s: s.deployments,
    lambda s: every(s.deployments.list),
    _deployment_view,
    _deployment_columns,
)
_ROUTES = _Kind(
    "Route",
    "route",
    records.Route,
    lambda s: s.routes,
    lambda s: every(s.routes.list),
    route_of,
    _route_columns,
    set_targets,
    "route",
)
_POLICIES = _Kind(
    "Policy",
    "policy",
    records.Policy,
    lambda s: s.policies,
    lambda s: every(s.policies.list),
    policy_of,
    _policy_columns,
    _bindings,
    compared=_policy_json,
)
_RATE_LIMITS = _Kind(
    "RateLimit",
    "rate limit",
    records.RateLimit,
    lambda s: s.rate_limits,
    lambda s: every(s.rate_limits.list),
    _rate_limit_view,
    _rate_limit_columns,
)
_BUDGETS = _Kind(
    "Budget",
    "budget",
    records.Budget,
    lambda s: s.budgets,
    lambda s: every(s.budgets.list),
    _budget_view,
    _budget_columns,
)


@dataclass
class _Load:
    store: OrgScope
    services: Services
    files: ConfigFiles
    prune: bool
    audit: Audit
    changes: int = 0
    at: str = "the files"
    """What is being applied, to name in an error."""
    places: dict[tuple[str, str], str] = field(default_factory=dict)

    async def record(
        self,
        action: str,
        target: tuple[str, UUID],
        *,
        before: dict[str, JsonValue] | None = None,
        after: dict[str, JsonValue] | None = None,
    ) -> None:
        self.changes += 1
        await self.audit.record(("system", None), action, target, before=before, after=after)

    def wanted[Spec: BaseModel](self, kind: str, spec_type: type[Spec]) -> dict[str, Spec]:
        found: dict[str, Spec] = {}
        for placed in self.files.documents:
            if placed.document.kind == kind:
                spec = placed.document.spec
                if not isinstance(spec, spec_type):
                    raise TypeError(f"a {kind} has a {type(spec).__name__}")
                found[placed.document.metadata.name] = spec
                self.places[kind, placed.document.metadata.name] = placed.where
        return found

    async def current[Spec: BaseModel, Row: records.Record](
        self, kind: _Kind[Spec, Row]
    ) -> dict[str, Resource[Spec]]:
        views = [await kind.view(self.store, row) for row in await kind.rows(self.store)]
        return {view.name: view for view in views}

    async def apply[Spec: BaseModel, Row: records.Record](
        self, kind: _Kind[Spec, Row], spec_type: type[Spec]
    ) -> dict[str, Spec]:
        """Create and update what the files want, and return it. Deletes come later, in the
        reverse order of kinds, once nothing the files keep refers to what goes."""
        wanted = self.wanted(kind.kind, spec_type)
        current = await self.current(kind)
        repository = kind.repository(self.store)
        for name, spec in wanted.items():
            self.at = self.places[kind.kind, name]
            existing = current.get(name)
            if existing is not None and kind.compared(existing.spec) == kind.compared(spec):
                continue
            columns = await kind.columns(self.store, self.services, spec)
            if existing is None:
                row_id = self.services.ids.new()
                row = await repository.add(
                    kind.record.from_row({"id": row_id, "name": name, **columns})
                )
            else:
                row_id = existing.id
                row = await repository.update(row_id, columns)
            if kind.then is not None:
                await kind.then(self.store, row_id, spec)
            after = _json(await kind.view(self.store, row))
            if existing is None:
                await self.record(f"create {kind.noun}", (kind.target, row_id), after=after)
            else:
                await self.record(
                    f"update {kind.noun}",
                    (kind.target, row_id),
                    before=_json(existing),
                    after=after,
                )
        return wanted

    async def remove[Spec: BaseModel, Row: records.Record](
        self, kind: _Kind[Spec, Row], wanted: dict[str, Spec]
    ) -> None:
        for name, view in (await self.current(kind)).items():
            if name in wanted:
                continue
            self.at = f"the {kind.noun} {name!r}, which the files no longer have"
            if kind is _ROUTES:
                await refuse_if_counted(self.store, view.id)
            elif kind.scope_type is not None:
                await refuse_if_in_use(self.store, kind.scope_type, view.id)
            if kind is _PROJECTS:
                await self.remove_keys(name, view.id)
            await kind.repository(self.store).delete(view.id)
            await self.record(f"delete {kind.noun}", (kind.target, view.id), before=_json(view))

    async def remove_keys(self, project: str, project_id: UUID) -> None:
        keys = await every(
            lambda *, after, limit: self.store.api_keys.list(
                where={"project_id": project_id}, after=after, limit=limit
            )
        )
        if not keys:
            return
        if not self.prune:
            revoked = sum(key.revoked_at is not None for key in keys)
            raise LoadError(
                f"the project {project!r} is gone from the files but still has "
                f"{len(keys) - revoked} active and {revoked} revoked gateway keys. "
                f"Set {PRUNE_SETTING}=true to delete them with it."
            )
        for key in keys:
            self.at = f"the key {key.prefix} of the project {project!r}"
            await refuse_if_in_use(self.store, "key", key.id)
            await self.store.api_keys.delete(key.id)
            await self.record("delete key", ("api_key", key.id), before=_json(key_of(key)))

    async def run(self) -> None:
        await self.load_credentials()
        teams = await self.apply(_TEAMS, TeamSpec)
        projects = await self.apply(_PROJECTS, ProjectSpec)
        providers = await self.apply(_PROVIDERS, ProviderSpec)
        deployments = await self.apply(_DEPLOYMENTS, DeploymentSpec)
        routes = await self.apply(_ROUTES, RouteSpec)
        policies = await self.apply(_POLICIES, PolicySpec)
        rate_limits = await self.apply(_RATE_LIMITS, RateLimitSpec)
        budgets = await self.apply(_BUDGETS, BudgetSpec)
        await self.remove(_BUDGETS, budgets)
        await self.remove(_RATE_LIMITS, rate_limits)
        await self.remove(_POLICIES, policies)
        await self.remove(_ROUTES, routes)
        await self.remove(_DEPLOYMENTS, deployments)
        await self.remove(_PROVIDERS, providers)
        await self.remove_credentials()
        await self.remove(_PROJECTS, projects)
        await self.remove(_TEAMS, teams)

    async def load_credentials(self) -> None:
        current = {row.name: row for row in await every(self.store.credentials.list)}
        for placed in self.files.documents:
            if not isinstance(placed.document, Credential):
                continue
            name = placed.document.metadata.name
            self.at = placed.where
            try:
                secret = _SECRET.validate_python(self.files.secrets[name])
            except ValidationError:
                raise LoadError(
                    f"{placed.where}: the secret of credential {name} is longer than 16384 "
                    "characters"
                ) from None
            existing = current.get(name)
            if existing is not None and self.unchanged(existing, secret):
                continue
            row_id = self.services.ids.new() if existing is None else existing.id
            sealed = crypto.seal(
                secret, org_id=self.store.org, credential_id=row_id, keyring=self.services.keyring
            )
            columns: dict[str, object] = {
                "ciphertext": sealed.ciphertext,
                "wrapped_dek": sealed.wrapped_dek,
                "kek_id": sealed.kek_id,
            }
            if existing is None:
                row = await self.store.credentials.add(
                    records.Credential.from_row(
                        {"id": row_id, "name": name, "kind": "api_key", **columns}
                    )
                )
                await self.record(
                    "create credential", ("credential", row.id), after=_json(credential_of(row))
                )
            else:
                row = await self.store.credentials.update(
                    row_id, {**columns, "rotated_at": datetime.now(UTC)}
                )
                await self.record(
                    "replace credential secret",
                    ("credential", row.id),
                    before=_json(credential_of(existing)),
                    after=_json(credential_of(row)),
                )

    def unchanged(self, row: records.Credential, secret: SecretStr) -> bool:
        box = crypto.Sealed(row.ciphertext, row.wrapped_dek, row.kek_id)
        try:
            stored = crypto.unseal(
                box, org_id=self.store.org, credential_id=row.id, keyring=self.services.keyring
            )
        except crypto.CredentialError:
            return False  # Its key-encryption key is gone: the file is the only copy left.
        return stored.get_secret_value() == secret.get_secret_value()

    async def remove_credentials(self) -> None:
        names = {
            placed.document.metadata.name
            for placed in self.files.documents
            if isinstance(placed.document, Credential)
        }
        for row in await every(self.store.credentials.list):
            if row.name in names:
                continue
            self.at = f"the credential {row.name!r}, which the files no longer have"
            await self.store.credentials.delete(row.id)
            await self.record(
                "delete credential", ("credential", row.id), before=_json(credential_of(row))
            )


_INTEGRITY: Final = {
    "23503": "other resources still use it",
    "23505": "one with that name already exists",
}
"""Clashes with what is stored, as the admin API names them."""


async def load_files(
    store: OrgScope, services: Services, files: ConfigFiles, *, prune: bool
) -> int:
    """Apply the files to the store, in the caller's transaction. Returns how many changes.

    Raises `LoadError` if anything stops it; the caller's transaction then undoes the rest.
    """
    await store.organization.lock()
    load = _Load(store, services, files, prune, Audit(store, services.ids, None))
    try:
        await load.run()
    except ApiError as error:
        raise LoadError(f"{load.at}: {error.message}") from None
    except IntegrityError as error:
        code = getattr(error.orig, "sqlstate", None)
        problem = _INTEGRITY.get(str(code), "the store refused the change")
        raise LoadError(f"{load.at}: {problem}") from None
    for placed in files.documents:
        if isinstance(placed.document, AlertSink):
            logger.warning(
                "%s: AlertSink documents are not used yet, so it is skipped", placed.where
            )
    return load.changes


async def load_once(services: Services, files: ConfigFiles, *, prune: bool) -> int | None:
    """Load the files in a transaction of their own. `None` if there is no organisation yet."""
    async with services.transaction() as connection:
        org = await lookups.the_organization(connection)
        if org is None:
            return None
        return await load_files(OrgScope(connection, org), services, files, prune=prune)


async def watch_files(
    services: Services, directory: Path, *, prune: bool, every_seconds: float
) -> None:
    """Load the files at start, and again whenever they change, until cancelled.

    A load that fails is tried again at every check, since what stopped it may clear without a
    change to the files. Gateways are told after each load that changed something.
    """
    loaded: str | None = None
    complaint: str | None = None
    while True:
        try:
            files = await anyio.to_thread.run_sync(read_config_files, directory)
            if files.fingerprint == loaded:
                complaint = None
            else:
                changes = await load_once(services, files, prune=prune)
                if changes is None:
                    complaint = _complain(
                        complaint, "waiting for `tallygate bootstrap`", logging.INFO
                    )
                else:
                    loaded, complaint = files.fingerprint, None
                    logger.info("loaded the config files: %d changes", changes)
                    if changes:
                        await services.announce()
        except (ConfigFilesError, LoadError) as error:
            complaint = _complain(complaint, f"cannot load the config files: {error}")
        except (SQLAlchemyError, OSError) as error:
            complaint = _complain(
                complaint,
                f"cannot load the config files: the store is unavailable ({type(error).__name__})",
            )
        except Exception as error:
            message = f"loading the config files failed: {type(error).__name__}"
            if message != complaint:
                logger.exception("%s", message)
            complaint = message
        await anyio.sleep(every_seconds)


def _complain(last: str | None, message: str, level: int = logging.ERROR) -> str:
    """Log a problem when it first appears, not at every check while it lasts."""
    if message != last:
        logger.log(level, "%s", message)
    return message
