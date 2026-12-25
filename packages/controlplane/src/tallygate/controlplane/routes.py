"""`/routes` and `/policies`.

Routes are the names that requests ask for, with the deployments that can answer them. Everyone
signed in reads them, to choose the routes a key may use. Policies run plugins, such as
guardrails, where their bindings say. Only organisation admins change either.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Response

from tallygate.config.documents import Binding, PolicySpec, Retry, RouteSpec, Timeouts
from tallygate.config.order import in_order
from tallygate.config.types import Scope
from tallygate.controlplane.context import ServicesDep
from tallygate.controlplane.errors import ApiError, not_found
from tallygate.controlplane.models import ApiModel
from tallygate.controlplane.pages import DEFAULT_LIMIT, Cursor, Limit, Page, next_cursor
from tallygate.controlplane.resources import (
    IfMatch,
    NewResource,
    Resource,
    ResourceChange,
    expected_version,
    found,
    named,
    stored,
    tag,
)
from tallygate.controlplane.roles import Access, allow
from tallygate.controlplane.scopes import Stored, describe, refuse_if_in_use, resolve
from tallygate.store import records
from tallygate.store.repositories import OrgScope

routes = APIRouter(prefix="/routes", tags=["routes"])
policies = APIRouter(prefix="/policies", tags=["policies"])


class Route(Resource[RouteSpec]):
    """A name that requests ask for, and the deployments that can answer it."""


class RoutePage(Page[Route]):
    pass


class NewRoute(NewResource[RouteSpec]):
    pass


class RouteChange(ResourceChange[RouteSpec]):
    pass


class ResolvedTarget(ApiModel):
    deployment: str
    provider: str
    upstream_model: str
    """What the provider calls the model."""
    priority: int
    weight: int


class Resolution(ApiModel):
    """The targets a request for the route would try, in order, as the stored config says.

    For a `weighted` route each request draws its own order, by weight. This is the most
    likely one: the heaviest first, and equal weights in the order listed. It is not the state
    of a gateway: each gateway process keeps its own circuit breakers, and leaves out a target
    it cannot set up, or one that cannot do what a request needs.
    """

    route: str
    enabled: bool
    """A disabled route answers no requests."""
    strategy: str
    targets: list[ResolvedTarget]
    """The order in which they are tried. Attempts start again at the first after the last."""
    disabled: list[str]
    """Deployments of the route that are disabled, which no request is sent to."""
    retry: Retry
    timeouts: Timeouts
    breakers: str = "not included: each gateway process keeps its own"


class Policy(Resource[PolicySpec]):
    """A plugin, such as a guardrail, with its settings and where it applies."""


class PolicyPage(Page[Policy]):
    pass


class NewPolicy(NewResource[PolicySpec]):
    pass


class PolicyChange(ResourceChange[PolicySpec]):
    pass


async def route_of(store: OrgScope, row: records.Route) -> Route:
    targets = await store.route_targets.list(row.id)
    ids = {target.deployment_id for target in targets}
    deployments = await store.deployments.list(among={"id": ids}, limit=500)
    names = {deployment.id: deployment.name for deployment in deployments}
    document = {
        "strategy": row.strategy,
        "targets": [
            {
                "deployment": names[target.deployment_id],
                "priority": target.priority,
                "weight": target.weight,
            }
            for target in targets
        ],
        "retry": row.retry,
        "timeouts": row.timeouts,
        "cache": row.cache,
        "enabled": row.enabled,
    }
    spec = RouteSpec.model_validate_json(json.dumps(document))
    return Route.model_validate({**stored(row), "name": row.name, "spec": spec})


def route_columns(spec: RouteSpec) -> dict[str, object]:
    return {
        "strategy": spec.strategy,
        "retry": spec.retry.model_dump(mode="json"),
        "timeouts": spec.timeouts.model_dump(mode="json"),
        "cache": spec.cache.model_dump(mode="json"),
        "enabled": spec.enabled,
    }


async def set_targets(store: OrgScope, route_id: UUID, spec: RouteSpec) -> None:
    targets = []
    for position, target in enumerate(spec.targets):
        deployment = await named(store.deployments, target.deployment, kind="deployment")
        targets.append(
            records.RouteTarget(
                route_id=route_id,
                deployment_id=deployment.id,
                position=position,
                priority=target.priority,
                weight=target.weight,
            )
        )
    await store.route_targets.replace(route_id, targets)


@routes.get("")
async def list_routes(
    access: Annotated[Access, allow("read", "routes")],
    cursor: Cursor = None,
    limit: Limit = DEFAULT_LIMIT,
) -> RoutePage:
    rows = await access.scope.routes.list(after=cursor, limit=limit)
    items = [await route_of(access.scope, row) for row in rows]
    return RoutePage(items=items, next_cursor=next_cursor(rows, limit, lambda row: row.id))


@routes.post("", status_code=201)
async def create_route(
    access: Annotated[Access, allow("write", "routes")],
    services: ServicesDep,
    new: NewRoute,
    response: Response,
) -> Route:
    row = await access.scope.routes.add(
        records.Route.from_row(
            {"id": services.ids.new(), "name": new.name, **route_columns(new.spec)}
        )
    )
    await set_targets(access.scope, row.id, new.spec)
    route = await route_of(access.scope, row)
    await access.record("create route", ("route", row.id), after=route.model_dump(mode="json"))
    tag(response, row.version)
    return route


@routes.get("/{route_id}")
async def get_route(
    access: Annotated[Access, allow("read", "routes")], route_id: UUID, response: Response
) -> Route:
    row = await found(access.scope.routes, route_id)
    tag(response, row.version)
    return await route_of(access.scope, row)


@routes.put("/{route_id}")
async def update_route(
    access: Annotated[Access, allow("write", "routes")],
    route_id: UUID,
    change: RouteChange,
    response: Response,
    if_match: IfMatch = None,
) -> Route:
    old = await found(access.scope.routes, route_id)
    before = await route_of(access.scope, old)
    # The route first, so that a stale If-Match stops the change before its targets move.
    row = await access.scope.routes.update(
        route_id, route_columns(change.spec), expected_version=expected_version(if_match)
    )
    await set_targets(access.scope, route_id, change.spec)
    after = await route_of(access.scope, row)
    await access.record(
        "update route",
        ("route", route_id),
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
    )
    tag(response, row.version)
    return after


@routes.delete("/{route_id}", status_code=204)
async def delete_route(
    access: Annotated[Access, allow("write", "routes")], route_id: UUID, if_match: IfMatch = None
) -> None:
    """Only a route without limits, budgets or policies that apply to it can be deleted."""
    old = await found(access.scope.routes, route_id)
    before = await route_of(access.scope, old)
    await refuse_if_counted(access.scope, route_id)
    await access.scope.routes.delete(route_id, expected_version=expected_version(if_match))
    await access.record("delete route", ("route", route_id), before=before.model_dump(mode="json"))


@routes.post("/{alias}/resolve")
async def resolve_route(
    access: Annotated[Access, allow("read", "routes")], alias: str
) -> Resolution:
    """Show what a request with this model would try. It changes nothing."""
    rows = await access.scope.routes.list(where={"name": alias}, limit=1)
    if not rows:
        raise not_found("route")
    route = await route_of(access.scope, rows[0])
    names = {target.deployment for target in route.spec.targets}
    deployments = {
        row.name: row
        for row in await access.scope.deployments.list(among={"name": names}, limit=500)
    }
    providers = {
        row.id: row.name
        for row in await access.scope.providers.list(
            among={"id": {row.provider_id for row in deployments.values()}}, limit=500
        )
    }
    # A fixed draw gives the weighted order most likely: the heaviest first, ties as listed.
    ordered = in_order(route.spec, lambda: 0.5)
    targets = [
        ResolvedTarget(
            deployment=target.deployment,
            provider=providers[deployments[target.deployment].provider_id],
            upstream_model=deployments[target.deployment].upstream_model,
            priority=target.priority,
            weight=target.weight,
        )
        for target in ordered
        if deployments[target.deployment].enabled
    ]
    return Resolution(
        route=route.name,
        enabled=route.spec.enabled,
        strategy=route.spec.strategy,
        targets=targets,
        disabled=[t.deployment for t in ordered if not deployments[t.deployment].enabled],
        retry=route.spec.retry,
        timeouts=route.spec.timeouts,
    )


async def refuse_if_counted(store: OrgScope, route_id: UUID) -> None:
    """A route can go only once no limit, budget or policy applies to it, and no rate limit
    counts requests to it."""
    await refuse_if_in_use(store, "route", route_id)
    if await store.rate_limits.list(where={"route_id": route_id}, limit=1):
        raise ApiError(409, "conflict", "rate limits still count requests to it")


async def policy_of(store: OrgScope, row: records.Policy) -> Policy:
    bindings = await store.policy_bindings.list(row.id)
    scopes = await describe(store, [(b.scope_type, b.scope_id) for b in bindings])
    spec = PolicySpec.model_validate(
        {
            "plugin": row.plugin,
            "config": row.config,
            "order": row.run_order,
            "bindings": [
                Binding.model_validate(
                    {"scope": scopes[b.scope_type, b.scope_id].scope, "enabled": b.enabled}
                )
                for b in bindings
            ],
        }
    )
    return Policy.model_validate({**stored(row), "name": row.name, "spec": spec})


async def _set_bindings(access: Access, policy_id: UUID, spec: PolicySpec) -> None:
    await set_bindings(access.scope, policy_id, spec, lambda scope: resolve(access, scope))


async def set_bindings(
    store: OrgScope,
    policy_id: UUID,
    spec: PolicySpec,
    resolve_scope: Callable[[Scope], Awaitable[Stored]],
) -> None:
    """Replace a policy's bindings, with each scope resolved by `resolve_scope`."""
    bindings = []
    for binding in spec.bindings:
        where = await resolve_scope(binding.scope)
        bindings.append(
            records.PolicyBinding(
                policy_id=policy_id,
                scope_type=where.scope_type,
                scope_id=where.scope_id,
                enabled=binding.enabled,
            )
        )
    if len({(b.scope_type, b.scope_id) for b in bindings}) != len(bindings):
        raise ApiError(422, "invalid_request", "a policy can be bound to a scope only once")
    await store.policy_bindings.replace(policy_id, bindings)


def policy_columns(spec: PolicySpec) -> dict[str, object]:
    return {"plugin": spec.plugin, "config": dict(spec.config), "run_order": spec.order}


@policies.get("")
async def list_policies(
    access: Annotated[Access, allow("read", "policies")],
    cursor: Cursor = None,
    limit: Limit = DEFAULT_LIMIT,
) -> PolicyPage:
    rows = await access.scope.policies.list(after=cursor, limit=limit)
    items = [await policy_of(access.scope, row) for row in rows]
    return PolicyPage(items=items, next_cursor=next_cursor(rows, limit, lambda row: row.id))


@policies.post("", status_code=201)
async def create_policy(
    access: Annotated[Access, allow("write", "policies")],
    services: ServicesDep,
    new: NewPolicy,
    response: Response,
) -> Policy:
    row = await access.scope.policies.add(
        records.Policy.from_row(
            {"id": services.ids.new(), "name": new.name, **policy_columns(new.spec)}
        )
    )
    await _set_bindings(access, row.id, new.spec)
    policy = await policy_of(access.scope, row)
    await access.record("create policy", ("policy", row.id), after=policy.model_dump(mode="json"))
    tag(response, row.version)
    return policy


@policies.get("/{policy_id}")
async def get_policy(
    access: Annotated[Access, allow("read", "policies")], policy_id: UUID, response: Response
) -> Policy:
    row = await found(access.scope.policies, policy_id)
    tag(response, row.version)
    return await policy_of(access.scope, row)


@policies.put("/{policy_id}")
async def update_policy(
    access: Annotated[Access, allow("write", "policies")],
    policy_id: UUID,
    change: PolicyChange,
    response: Response,
    if_match: IfMatch = None,
) -> Policy:
    old = await found(access.scope.policies, policy_id)
    before = await policy_of(access.scope, old)
    row = await access.scope.policies.update(
        policy_id, policy_columns(change.spec), expected_version=expected_version(if_match)
    )
    await _set_bindings(access, policy_id, change.spec)
    after = await policy_of(access.scope, row)
    await access.record(
        "update policy",
        ("policy", policy_id),
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
    )
    tag(response, row.version)
    return after


@policies.delete("/{policy_id}", status_code=204)
async def delete_policy(
    access: Annotated[Access, allow("write", "policies")],
    policy_id: UUID,
    if_match: IfMatch = None,
) -> None:
    """Its bindings go with it."""
    old = await found(access.scope.policies, policy_id)
    before = await policy_of(access.scope, old)
    await access.scope.policies.delete(policy_id, expected_version=expected_version(if_match))
    await access.record(
        "delete policy", ("policy", policy_id), before=before.model_dump(mode="json")
    )
