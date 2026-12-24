"""`/rate-limits` and `/budgets`.

Each belongs to the team that owns its scope: a team's admins manage those on the team, its
projects and their keys, and its billing role reads its budgets. Those on the organisation or on
a route are for organisation admins only. Moving one to another scope needs the right role for
both.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Response

from tallygate.config.documents import BudgetSpec, RateLimitSpec
from tallygate.controlplane.context import ServicesDep
from tallygate.controlplane.errors import ApiError
from tallygate.controlplane.pages import DEFAULT_LIMIT, Cursor, Limit, Page, next_cursor
from tallygate.controlplane.resources import (
    IfMatch,
    NewResource,
    Resource,
    ResourceChange,
    expected_version,
    found,
    stored,
    tag,
)
from tallygate.controlplane.roles import Access, allow
from tallygate.controlplane.scopes import Described, Stored, describe, resolve
from tallygate.core.money import Money
from tallygate.store import records
from tallygate.store.repositories import OrgScope

rate_limits = APIRouter(prefix="/rate-limits", tags=["rate limits"])
budgets = APIRouter(prefix="/budgets", tags=["budgets"])


class RateLimit(Resource[RateLimitSpec]):
    """How fast something can send requests."""


class RateLimitPage(Page[RateLimit]):
    pass


class NewRateLimit(NewResource[RateLimitSpec]):
    pass


class RateLimitChange(ResourceChange[RateLimitSpec]):
    pass


class Budget(Resource[BudgetSpec]):
    """How much something can spend in a period."""


class BudgetPage(Page[Budget]):
    pass


class NewBudget(NewResource[BudgetSpec]):
    pass


class BudgetChange(ResourceChange[BudgetSpec]):
    pass


async def _route_names(store: OrgScope, rows: list[records.RateLimit]) -> dict[UUID, str]:
    ids = {row.route_id for row in rows if row.route_id is not None}
    if not ids:
        return {}
    return {route.id: route.name for route in await store.routes.list(among={"id": ids}, limit=500)}


def rate_limit_of(row: records.RateLimit, where: Described, route: str | None) -> RateLimit:
    spec = RateLimitSpec.model_validate(
        {
            "scope": where.scope,
            "route": route,
            "requestsPerMinute": row.requests_per_minute,
            "inputTokensPerMinute": row.input_tokens_per_minute,
            "outputTokensPerMinute": row.output_tokens_per_minute,
            "maxConcurrent": row.max_concurrent,
            "onStoreFailure": row.on_store_failure,
        }
    )
    return RateLimit.model_validate({**stored(row), "name": row.name, "spec": spec})


def budget_of(row: records.Budget, where: Described) -> Budget:
    spec = BudgetSpec.model_validate(
        {
            "scope": where.scope,
            "period": row.period,
            "limitUsd": Money(row.limit_micros),
            "action": row.action,
            "alertAt": row.alert_thresholds,
            "timezone": row.timezone,
            "onStoreFailure": row.on_store_failure,
        }
    )
    return Budget.model_validate({**stored(row), "name": row.name, "spec": spec})


async def _one_rate_limit(store: OrgScope, row: records.RateLimit) -> tuple[RateLimit, Described]:
    where = (await describe(store, [(row.scope_type, row.scope_id)]))[row.scope_type, row.scope_id]
    routes = await _route_names(store, [row])
    route = None if row.route_id is None else routes[row.route_id]
    return rate_limit_of(row, where, route), where


async def _one_budget(store: OrgScope, row: records.Budget) -> tuple[Budget, Described]:
    where = (await describe(store, [(row.scope_type, row.scope_id)]))[row.scope_type, row.scope_id]
    return budget_of(row, where), where


async def _rate_limit_columns(access: Access, spec: RateLimitSpec) -> dict[str, object]:
    """The columns, after checking the caller's role for the scope."""
    where = await resolve(access, spec.scope)
    access.check(where.team)
    return await rate_limit_columns(access.scope, where, spec)


async def rate_limit_columns(
    store: OrgScope, where: Stored, spec: RateLimitSpec
) -> dict[str, object]:
    """The columns, for a scope already resolved. It checks no role."""
    route_id = None
    if spec.route is not None:
        routes = await store.routes.list(where={"name": spec.route}, limit=1)
        if not routes:
            raise ApiError(422, "invalid_request", f"there is no route called {spec.route!r}")
        route_id = routes[0].id
    return {
        "scope_type": where.scope_type,
        "scope_id": where.scope_id,
        "route_id": route_id,
        "requests_per_minute": spec.requests_per_minute,
        "input_tokens_per_minute": spec.input_tokens_per_minute,
        "output_tokens_per_minute": spec.output_tokens_per_minute,
        "max_concurrent": spec.max_concurrent,
        "on_store_failure": spec.on_store_failure,
    }


async def _budget_columns(access: Access, spec: BudgetSpec) -> dict[str, object]:
    """The columns, after checking the caller's role for the scope."""
    where = await resolve(access, spec.scope)
    access.check(where.team)
    return budget_columns(where, spec)


def budget_columns(where: Stored, spec: BudgetSpec) -> dict[str, object]:
    """The columns, for a scope already resolved. It checks no role."""
    return {
        "scope_type": where.scope_type,
        "scope_id": where.scope_id,
        "period": spec.period,
        "limit_micros": spec.limit_usd.micros,
        "action": spec.action,
        "alert_thresholds": list(spec.alert_at),
        "timezone": spec.timezone,
        "on_store_failure": spec.on_store_failure,
    }


async def _visible[Row: records.RateLimit | records.Budget](
    access: Access,
    every: Callable[[], Awaitable[list[Row]]],
    of_teams: Callable[[frozenset[UUID]], Awaitable[list[Row]]],
) -> list[Row]:
    visible = access.visible_teams()
    return await every() if visible is None else await of_teams(visible)


@rate_limits.get("")
async def list_rate_limits(
    access: Annotated[Access, allow("read", "rate_limits")],
    cursor: Cursor = None,
    limit: Limit = DEFAULT_LIMIT,
) -> RateLimitPage:
    """The rate limits you can see."""
    store = access.scope
    rows = await _visible(
        access,
        lambda: store.rate_limits.list(after=cursor, limit=limit),
        lambda teams: store.rate_limits.of_teams(teams, after=cursor, limit=limit),
    )
    scopes = await describe(store, [(row.scope_type, row.scope_id) for row in rows])
    routes = await _route_names(store, rows)
    items = [
        rate_limit_of(
            row,
            scopes[row.scope_type, row.scope_id],
            None if row.route_id is None else routes[row.route_id],
        )
        for row in rows
    ]
    return RateLimitPage(items=items, next_cursor=next_cursor(rows, limit, lambda row: row.id))


@rate_limits.post("", status_code=201)
async def create_rate_limit(
    access: Annotated[Access, allow("write", "rate_limits")],
    services: ServicesDep,
    new: NewRateLimit,
    response: Response,
) -> RateLimit:
    values = await _rate_limit_columns(access, new.spec)
    row = await access.scope.rate_limits.add(
        records.RateLimit.from_row({"id": services.ids.new(), "name": new.name, **values})
    )
    rate_limit, _ = await _one_rate_limit(access.scope, row)
    await access.record(
        "create rate limit", ("rate_limit", row.id), after=rate_limit.model_dump(mode="json")
    )
    tag(response, row.version)
    return rate_limit


@rate_limits.get("/{rate_limit_id}")
async def get_rate_limit(
    access: Annotated[Access, allow("read", "rate_limits")],
    rate_limit_id: UUID,
    response: Response,
) -> RateLimit:
    row = await found(access.scope.rate_limits, rate_limit_id)
    rate_limit, where = await _one_rate_limit(access.scope, row)
    access.check(where.team)
    tag(response, row.version)
    return rate_limit


@rate_limits.put("/{rate_limit_id}")
async def update_rate_limit(
    access: Annotated[Access, allow("write", "rate_limits")],
    rate_limit_id: UUID,
    change: RateLimitChange,
    response: Response,
    if_match: IfMatch = None,
) -> RateLimit:
    old = await found(access.scope.rate_limits, rate_limit_id)
    before, where = await _one_rate_limit(access.scope, old)
    access.check(where.team)
    row = await access.scope.rate_limits.update(
        rate_limit_id,
        await _rate_limit_columns(access, change.spec),
        expected_version=expected_version(if_match),
    )
    after, _ = await _one_rate_limit(access.scope, row)
    await access.record(
        "update rate limit",
        ("rate_limit", rate_limit_id),
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
    )
    tag(response, row.version)
    return after


@rate_limits.delete("/{rate_limit_id}", status_code=204)
async def delete_rate_limit(
    access: Annotated[Access, allow("write", "rate_limits")],
    rate_limit_id: UUID,
    if_match: IfMatch = None,
) -> None:
    old = await found(access.scope.rate_limits, rate_limit_id)
    before, where = await _one_rate_limit(access.scope, old)
    access.check(where.team)
    await access.scope.rate_limits.delete(
        rate_limit_id, expected_version=expected_version(if_match)
    )
    await access.record(
        "delete rate limit", ("rate_limit", rate_limit_id), before=before.model_dump(mode="json")
    )


@budgets.get("")
async def list_budgets(
    access: Annotated[Access, allow("read", "budgets")],
    cursor: Cursor = None,
    limit: Limit = DEFAULT_LIMIT,
) -> BudgetPage:
    """The budgets you can see."""
    store = access.scope
    rows = await _visible(
        access,
        lambda: store.budgets.list(after=cursor, limit=limit),
        lambda teams: store.budgets.of_teams(teams, after=cursor, limit=limit),
    )
    scopes = await describe(store, [(row.scope_type, row.scope_id) for row in rows])
    items = [budget_of(row, scopes[row.scope_type, row.scope_id]) for row in rows]
    return BudgetPage(items=items, next_cursor=next_cursor(rows, limit, lambda row: row.id))


@budgets.post("", status_code=201)
async def create_budget(
    access: Annotated[Access, allow("write", "budgets")],
    services: ServicesDep,
    new: NewBudget,
    response: Response,
) -> Budget:
    values = await _budget_columns(access, new.spec)
    row = await access.scope.budgets.add(
        records.Budget.from_row({"id": services.ids.new(), "name": new.name, **values})
    )
    budget, _ = await _one_budget(access.scope, row)
    await access.record("create budget", ("budget", row.id), after=budget.model_dump(mode="json"))
    tag(response, row.version)
    return budget


@budgets.get("/{budget_id}")
async def get_budget(
    access: Annotated[Access, allow("read", "budgets")], budget_id: UUID, response: Response
) -> Budget:
    row = await found(access.scope.budgets, budget_id)
    budget, where = await _one_budget(access.scope, row)
    access.check(where.team)
    tag(response, row.version)
    return budget


@budgets.put("/{budget_id}")
async def update_budget(
    access: Annotated[Access, allow("write", "budgets")],
    budget_id: UUID,
    change: BudgetChange,
    response: Response,
    if_match: IfMatch = None,
) -> Budget:
    old = await found(access.scope.budgets, budget_id)
    before, where = await _one_budget(access.scope, old)
    access.check(where.team)
    row = await access.scope.budgets.update(
        budget_id,
        await _budget_columns(access, change.spec),
        expected_version=expected_version(if_match),
    )
    after, _ = await _one_budget(access.scope, row)
    await access.record(
        "update budget",
        ("budget", budget_id),
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
    )
    tag(response, row.version)
    return after


@budgets.delete("/{budget_id}", status_code=204)
async def delete_budget(
    access: Annotated[Access, allow("write", "budgets")], budget_id: UUID, if_match: IfMatch = None
) -> None:
    old = await found(access.scope.budgets, budget_id)
    before, where = await _one_budget(access.scope, old)
    access.check(where.team)
    await access.scope.budgets.delete(budget_id, expected_version=expected_version(if_match))
    await access.record(
        "delete budget", ("budget", budget_id), before=before.model_dump(mode="json")
    )
