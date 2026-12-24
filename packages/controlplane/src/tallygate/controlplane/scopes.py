"""Scopes: what a rate limit, budget or policy applies to (ADR 0019).

A document names its scope (`{"team": "search"}`, `{"key": "<prefix>"}`); the store keeps its
type and id. A scope's owner is the team whose admins may manage what applies to it: the team
itself, a project's team, or the team of a key's project. The organisation and routes have no
team, so only organisation admins manage what applies to them.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from tallygate.config.types import Scope
from tallygate.controlplane.errors import ApiError, not_found
from tallygate.controlplane.roles import Access
from tallygate.store import records
from tallygate.store.repositories import OrgScope


@dataclass(frozen=True)
class Stored:
    """A scope as the store keeps it, and the team that owns it."""

    scope_type: str
    scope_id: UUID
    team: UUID | None


type Missing = Callable[[str, str], ApiError]
"""The error for a kind of resource and a name that the store does not have."""


def unknown(kind: str, name: str) -> ApiError:
    return ApiError(422, "invalid_request", f"there is no {kind} called {name!r}")


def _missing(access: Access, kind: str, name: str) -> ApiError:
    """An unknown name: a 422 for an organisation admin, else the 404 of what cannot be seen."""
    if access.caller.org_admin:
        return unknown(kind, name)
    return not_found()


async def resolve(access: Access, scope: Scope) -> Stored:
    """The stored form of a document's scope, for a caller. Raises if the name is unknown."""
    return await resolve_in(
        access.scope, scope, missing=lambda kind, name: _missing(access, kind, name)
    )


async def resolve_in(store: OrgScope, scope: Scope, *, missing: Missing = unknown) -> Stored:
    """The stored form of a document's scope. Raises `missing` if the name is unknown.

    It checks no role: a caller's handler checks the role for the scope's team.
    """
    if scope.org:
        return Stored("org", store.org, None)
    if scope.team is not None:
        teams = await store.teams.list(where={"name": scope.team}, limit=1)
        if not teams:
            raise missing("team", scope.team)
        return Stored("team", teams[0].id, teams[0].id)
    if scope.project is not None:
        projects = await store.projects.list(where={"name": scope.project}, limit=1)
        if not projects:
            raise missing("project", scope.project)
        return Stored("project", projects[0].id, projects[0].team_id)
    if scope.key is not None:
        keys = await store.api_keys.list(where={"prefix": scope.key}, limit=1)
        if not keys:
            raise missing("key", scope.key)
        project = await store.projects.get(keys[0].project_id)
        if project is None:
            raise not_found()
        return Stored("key", keys[0].id, project.team_id)
    if scope.route is not None:
        routes = await store.routes.list(where={"name": scope.route}, limit=1)
        if not routes:
            raise missing("route", scope.route)
        return Stored("route", routes[0].id, None)
    raise ValueError("a scope names nothing")  # The Scope model already refuses this.


@dataclass(frozen=True)
class Described:
    """A stored scope as a document writes it, and the team that owns it."""

    scope: Scope
    team: UUID | None


async def describe(
    store: OrgScope, stored: list[tuple[str, UUID]]
) -> dict[tuple[str, UUID], Described]:
    """Document scopes for stored ones, with a few queries for any number of them."""
    ids: dict[str, set[UUID]] = {}
    for scope_type, scope_id in stored:
        ids.setdefault(scope_type, set()).add(scope_id)
    found: dict[tuple[str, UUID], Described] = {}
    for scope_id in ids.get("org", set()):
        found["org", scope_id] = Described(Scope.model_validate({"org": True}), None)
    if teams := ids.get("team"):
        for team in await store.teams.list(among={"id": teams}, limit=500):
            found["team", team.id] = Described(Scope.model_validate({"team": team.name}), team.id)
    keys: list[records.ApiKey] = []
    if key_ids := ids.get("key"):
        keys = await store.api_keys.list(among={"id": key_ids}, limit=500)
    project_ids = ids.get("project", set()) | {key.project_id for key in keys}
    projects: dict[UUID, records.Project] = {}
    if project_ids:
        listed = await store.projects.list(among={"id": project_ids}, limit=500)
        projects = {project.id: project for project in listed}
    for project_id in ids.get("project", set()) & set(projects):
        project = projects[project_id]
        scope = Scope.model_validate({"project": project.name})
        found["project", project_id] = Described(scope, project.team_id)
    for key in keys:
        if key.project_id in projects:
            scope = Scope.model_validate({"key": key.prefix})
            found["key", key.id] = Described(scope, projects[key.project_id].team_id)
    if routes := ids.get("route"):
        for route in await store.routes.list(among={"id": routes}, limit=500):
            found["route", route.id] = Described(Scope.model_validate({"route": route.name}), None)
    lost = [item for item in stored if item not in found]
    if lost:
        raise LookupError(f"scopes that name nothing: {lost}")
    return found


async def describe_one(store: OrgScope, scope_type: str, scope_id: UUID) -> Described:
    return (await describe(store, [(scope_type, scope_id)]))[scope_type, scope_id]


async def refuse_if_in_use(store: OrgScope, scope_type: str, scope_id: UUID) -> None:
    """Deleting what a limit, budget or policy applies to would leave them applying to nothing."""
    if await store.scopes.in_use(scope_type, scope_id):
        raise ApiError(409, "conflict", "rate limits, budgets or policies still apply to it")
