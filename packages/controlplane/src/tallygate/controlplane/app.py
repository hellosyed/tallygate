"""The admin API, at `/admin/v1`."""

from __future__ import annotations

from typing import Final

from fastapi import APIRouter, FastAPI

from tallygate.controlplane import auth, errors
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
    api.include_router(auth.router)
    app.include_router(api)
    return app
