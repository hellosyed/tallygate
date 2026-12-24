"""Errors of the admin API, all in one shape: `{"error": {"type": ..., "message": ...}}`."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from starlette.exceptions import HTTPException

from tallygate.controlplane.models import ApiModel
from tallygate.store.repositories import NotFoundError, VersionConflictError

if TYPE_CHECKING:
    from fastapi import FastAPI, Request


class Problem(ApiModel):
    type: str
    """What went wrong, for programs: `not_found`, `conflict`, `invalid_request`."""
    message: str
    """What went wrong, for people."""


class ErrorBody(ApiModel):
    """The answer to every request that does not succeed."""

    error: Problem


RESPONSES: dict[int | str, dict[str, object]] = {
    "4XX": {"model": ErrorBody, "description": "The request did not succeed"},
}
"""For the OpenAPI description. It also keeps FastAPI from describing a 422 of its own."""


class ApiError(Exception):
    """An answer other than success. Raising it also undoes the request's changes."""

    def __init__(
        self, status: int, kind: str, message: str, headers: dict[str, str] | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.message = message
        self.headers = headers


def not_found(what: str = "resource") -> ApiError:
    return ApiError(404, "not_found", f"no such {what}")


def forbidden() -> ApiError:
    return ApiError(403, "forbidden", "your role does not allow this")


def error_response(
    status: int, kind: str, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    return JSONResponse(
        {"error": {"type": kind, "message": message}}, status_code=status, headers=headers
    )


async def _api_error(_request: Request, error: Exception) -> JSONResponse:
    if not isinstance(error, ApiError):
        raise error
    return error_response(error.status, error.kind, error.message, error.headers)


async def _http_error(_request: Request, error: Exception) -> JSONResponse:
    if not isinstance(error, HTTPException):
        raise error
    return error_response(error.status_code, "http_error", str(error.detail))


async def _invalid(_request: Request, error: Exception) -> JSONResponse:
    if not isinstance(error, RequestValidationError):
        raise error
    problems = "; ".join(
        f"{'.'.join(str(part) for part in problem['loc'])}: {problem['msg']}"
        for problem in error.errors()
    )
    return error_response(422, "invalid_request", problems)


async def _not_found(_request: Request, error: Exception) -> JSONResponse:
    del error  # Its message names a table and an id, which the caller does not need.
    return error_response(404, "not_found", "no such resource")


async def _conflict(_request: Request, error: Exception) -> JSONResponse:
    del error
    return error_response(412, "version_conflict", "it has changed since that version")


_UNIQUE_VIOLATION = "23505"
_FOREIGN_KEY_VIOLATION = "23503"


async def _integrity(_request: Request, error: Exception) -> JSONResponse:
    """A clash with what is stored. The database's message is not passed on: it quotes values."""
    if not isinstance(error, IntegrityError):
        raise error
    code = getattr(error.orig, "sqlstate", None)
    if code == _UNIQUE_VIOLATION:
        return error_response(409, "conflict", "one with that name already exists")
    if code == _FOREIGN_KEY_VIOLATION:
        return error_response(409, "conflict", "other resources still use it")
    raise error


def install(app: FastAPI) -> None:
    app.add_exception_handler(ApiError, _api_error)
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _invalid)
    app.add_exception_handler(NotFoundError, _not_found)
    app.add_exception_handler(VersionConflictError, _conflict)
    app.add_exception_handler(IntegrityError, _integrity)
