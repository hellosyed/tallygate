"""Signing in and out (ADR 0018)."""

from __future__ import annotations

from datetime import UTC, datetime
from functools import cache
from typing import Annotated, Literal
from uuid import UUID

import anyio.to_thread
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import APIRouter, Request, Response, params
from fastapi.responses import JSONResponse
from pydantic import Field, SecretStr

from tallygate.config import tokens
from tallygate.controlplane import audit
from tallygate.controlplane.context import (
    SESSION_COOKIE,
    Caller,
    Connection,
    Principal,
    Services,
    ServicesDep,
    csrf_token,
)
from tallygate.controlplane.errors import ApiError, error_response
from tallygate.controlplane.models import ApiModel
from tallygate.controlplane.roles import Anyone, Myself
from tallygate.store import lookups, records
from tallygate.store.repositories import OrgScope

router = APIRouter(prefix="/auth", tags=["auth"])


class SignIn(ApiModel):
    email: Annotated[str, Field(min_length=3, max_length=320)]
    password: Annotated[SecretStr, Field(min_length=1, max_length=1024)]


class PasswordChange(ApiModel):
    current_password: Annotated[SecretStr, Field(min_length=1, max_length=1024)]
    new_password: Annotated[SecretStr, Field(min_length=12, max_length=1024)]
    """At least 12 characters."""


class TeamRole(ApiModel):
    team_id: UUID
    role: str


class Me(ApiModel):
    """Who is calling."""

    actor_type: Literal["user", "admin_token"]
    id: UUID
    name: str
    email: str | None
    """For people only."""
    org_admin: bool
    teams: list[TeamRole]
    csrf_token: str | None
    """For sessions only: send it in `x-tallygate-csrf` with every change."""


def _failed() -> JSONResponse:
    # One answer for every reason, so that it says nothing about which addresses exist.
    return error_response(401, "sign_in_failed", "wrong email address or password")


@cache
def _stand_in(passwords: PasswordHasher) -> str:
    """A hash to check against when there is none, so that every attempt costs the same."""
    return passwords.hash(tokens.random_text())


def _password_matches(passwords: PasswordHasher, stored: str | None, password: str) -> bool:
    try:
        passwords.verify(_stand_in(passwords) if stored is None else stored, password)
    except (InvalidHashError, VerificationError):
        return False
    return stored is not None


def _me(caller: Principal, name: str, email: str | None, csrf: str | None) -> Me:
    teams = [TeamRole(team_id=team, role=role) for team, role in sorted(caller.teams.items())]
    return Me(
        actor_type=caller.actor_type,
        id=caller.actor_id,
        name=name,
        email=email,
        org_admin=caller.org_admin,
        teams=teams,
        csrf_token=csrf,
    )


async def _count_failure(
    scope: OrgScope, found: Services, request: Request, user: records.User
) -> None:
    settings = found.settings
    counted = await scope.users.count_wrong_password(
        user.id, lock_after=settings.lock_after, lock_for=settings.lock_for
    )
    log = audit.Audit(scope, found.ids, request)
    await log.record(("system", None), "sign in failed", ("user", user.id))
    if counted.failed_logins == settings.lock_after:
        await log.record(("system", None), "lock", ("user", user.id))


@router.post(
    "/login",
    dependencies=[params.Depends(Anyone())],
    responses={401: {"description": "Wrong email address or password"}},
)
async def sign_in(
    body: SignIn, request: Request, opened: Connection, found: ServicesDep
) -> Response:
    """Start a session. The cookie is set, and the CSRF token is in the answer."""
    passwords, password = found.passwords, body.password.get_secret_value()
    row = await lookups.user_by_email(opened, body.email.strip().lower())
    stored = None if row is None else row[1].password_hash
    matches = await anyio.to_thread.run_sync(_password_matches, passwords, stored, password)
    if row is None:
        return _failed()
    org, user = row
    scope, now = OrgScope(opened, org), datetime.now(UTC)
    if user.disabled_at is not None:
        return _failed()
    if user.locked_until is not None and user.locked_until > now:
        return _failed()
    if not matches:
        await _count_failure(scope, found, request, user)
        return _failed()

    newer = None
    if stored is not None and passwords.check_needs_rehash(stored):
        newer = await anyio.to_thread.run_sync(passwords.hash, password)
    await scope.users.signed_in(user.id, password_hash=newer)

    secret = tokens.random_text()
    csrf = csrf_token(found.pepper, secret)
    session = await scope.sessions.add(
        records.Session(
            id=found.ids.new(),
            user_id=user.id,
            secret_hmac=found.pepper.digest("session", secret),
            csrf_hmac=found.pepper.digest("csrf", csrf),
            expires_at=now + found.settings.session_lifetime,
        )
    )
    log = audit.Audit(scope, found.ids, request)
    await log.record(("user", user.id), "sign in", ("user", user.id))
    teams = {m.team_id: m.role for m in await scope.memberships.list(user_id=user.id)}
    caller = Principal(org, "user", user.id, user.is_org_admin, teams, session.id)
    response = JSONResponse(_me(caller, user.name, user.email, csrf).model_dump(mode="json"))
    response.set_cookie(
        SESSION_COOKIE,
        f"{session.id}.{secret}",
        max_age=int(found.settings.session_lifetime.total_seconds()),
        path="/admin",
        secure=found.settings.secure_cookies,
        httponly=True,
        samesite="strict",
    )
    return response


@router.post("/logout", status_code=204, dependencies=[params.Depends(Myself())])
async def sign_out(
    caller: Caller, request: Request, opened: Connection, found: ServicesDep
) -> Response:
    """End this session. Admin tokens have no session to end."""
    if caller.session_id is None:
        raise ApiError(400, "not_a_session", "only a session can sign out; revoke tokens instead")
    scope = OrgScope(opened, caller.org)
    await scope.sessions.end(caller.session_id)
    log = audit.Audit(scope, found.ids, request)
    await log.record(audit.actor_of(caller), "sign out", ("user", caller.actor_id))
    response = Response(status_code=204)
    response.delete_cookie(
        SESSION_COOKIE,
        path="/admin",
        secure=found.settings.secure_cookies,
        httponly=True,
        samesite="strict",
    )
    return response


@router.post(
    "/password",
    status_code=204,
    dependencies=[params.Depends(Myself())],
    responses={403: {"description": "The current password is wrong"}},
)
async def change_password(
    body: PasswordChange, caller: Caller, request: Request, opened: Connection, found: ServicesDep
) -> Response:
    """Set your own password. Every one of your sessions ends, this one too: sign in again.

    A wrong current password counts towards locking the account, as at sign-in.
    """
    if caller.actor_type != "user":
        raise ApiError(400, "not_a_user", "admin tokens have no password")
    scope = OrgScope(opened, caller.org)
    user = await scope.users.get(caller.actor_id)
    if user is None:
        raise ApiError(404, "not_found", "no such user")
    if user.locked_until is not None and user.locked_until > datetime.now(UTC):
        # As at sign-in: a session must not be a way round the lockout.
        return error_response(403, "wrong_password", "the current password is wrong")
    passwords = found.passwords
    current = body.current_password.get_secret_value()
    if not await anyio.to_thread.run_sync(
        _password_matches, passwords, user.password_hash, current
    ):
        await _count_failure(scope, found, request, user)
        return error_response(403, "wrong_password", "the current password is wrong")
    newer = await anyio.to_thread.run_sync(passwords.hash, body.new_password.get_secret_value())
    await scope.users.signed_in(user.id, password_hash=newer)
    await scope.sessions.end_all(user.id)
    log = audit.Audit(scope, found.ids, request)
    await log.record(audit.actor_of(caller), "change password", ("user", user.id))
    response = Response(status_code=204)
    response.delete_cookie(
        SESSION_COOKIE,
        path="/admin",
        secure=found.settings.secure_cookies,
        httponly=True,
        samesite="strict",
    )
    return response


@router.get("/me", dependencies=[params.Depends(Myself())])
async def me(caller: Caller, request: Request, opened: Connection, found: ServicesDep) -> Me:
    """Who is calling, with the CSRF token of a session."""
    scope = OrgScope(opened, caller.org)
    if caller.actor_type == "admin_token":
        token = await scope.admin_tokens.get(caller.actor_id)
        if token is None:
            raise ApiError(401, "unauthenticated", "the token is gone")
        return _me(caller, token.name, None, None)
    user = await scope.users.get(caller.actor_id)
    if user is None:
        raise ApiError(401, "unauthenticated", "the user is gone")
    cookie = request.cookies.get(SESSION_COOKIE, "")
    return _me(caller, user.name, user.email, csrf_token(found.pepper, cookie.partition(".")[2]))
