"""The admin API, at `/admin/v1`."""

from __future__ import annotations

from typing import Final

from fastapi import APIRouter, Depends, FastAPI
from fastapi.routing import APIRoute

from tallygate.controlplane import (
    admin_tokens,
    announce,
    audit_events,
    auth,
    credentials,
    errors,
    keys,
    limits,
    org,
    projects,
    providers,
    routes,
    teams,
    users,
)
from tallygate.controlplane.context import Services

PREFIX: Final = "/admin/v1"


def operation_id(route: APIRoute) -> str:
    """The handler's name: `list_teams`, `rotate_key`."""
    return route.name


def create_app(services: Services) -> FastAPI:
    app = FastAPI(
        title="TallyGate admin API",
        version="v1",
        openapi_url=f"{PREFIX}/openapi.json",
        docs_url=None,
        redoc_url=None,
        # One schema for what is sent and what comes back, and operations named after their
        # handlers, so that the generated client reads well (ADR 0020).
        separate_input_output_schemas=False,
        generate_unique_id_function=operation_id,
    )
    app.state.services = services
    errors.install(app)
    api = APIRouter(prefix=PREFIX, responses=errors.RESPONSES)
    # What these change is in the snapshot, so gateways are told when it does.
    in_snapshot = [
        teams.router,
        projects.router,
        keys.router,
        credentials.router,
        providers.providers,
        providers.deployments,
        routes.routes,
        routes.policies,
        limits.rate_limits,
        limits.budgets,
    ]
    for router in (
        auth.router,
        org.router,
        users.router,
        teams.router,
        projects.router,
        keys.router,
        admin_tokens.router,
        credentials.router,
        providers.providers,
        providers.deployments,
        routes.routes,
        routes.policies,
        limits.rate_limits,
        limits.budgets,
    ):
        marked = (
            [Depends(announce.changes_config)]
            if any(router is found for found in in_snapshot)
            else []
        )
        api.include_router(router, dependencies=marked)
    api.include_router(audit_events.router)
    app.include_router(api)
    return app
