"""The admin API, at `/admin/v1`."""

from __future__ import annotations

from typing import Final

from fastapi import APIRouter, FastAPI

from tallygate.controlplane import (
    admin_tokens,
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


def create_app(services: Services) -> FastAPI:
    app = FastAPI(
        title="TallyGate admin API",
        version="v1",
        openapi_url=f"{PREFIX}/openapi.json",
        docs_url=None,
        redoc_url=None,
    )
    app.state.services = services
    errors.install(app)
    api = APIRouter(prefix=PREFIX)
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
        api.include_router(router)
    api.include_router(audit_events.router)
    app.include_router(api)
    return app
