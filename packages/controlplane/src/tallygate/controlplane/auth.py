"""Signing in and out (ADR 0018)."""

from __future__ import annotations

import math
from dataclasses import dataclass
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
from tallygate.controlplane.addresses import client_address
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


@dataclass(frozen=True)
class Attempt:
    """One try at a password, counted before it is checked (ADR 0018)."""

    pair: bytes
    """The key of the email and the address together."""
    address: bytes
    """The key of the address alone."""


async def _start_attempt(scope: OrgScope, found: Services, request: Request, email: str) -> Attempt:
    """Count a try, or refuse it with 429 if the email and address, or the address, must wait.

    A refusal undoes the request's changes, so a refused try is not counted. Emails the
    organisation does not know are counted the same way, so the answer says nothing about
    which exist.
    """
    settings = found.settings
    address = client_address(request, settings.trusted_proxies)
    where = "unknown" if address is None else address.compressed
    attempt = Attempt(
        pair=found.pepper.digest("sign in", f"email {email}\naddress {where}"),
        address=found.pepper.digest("sign in", f"address {where}"),
    )
    attempts = scope.sign_in_attempts
    await attempts.forget_old(settings.sign_in_delays(settings.sign_in_free_attempts))
    waits = [
        await attempts.reserve(
            attempt.address, settings.sign_in_delays(settings.sign_in_address_free_attempts)
        ),
        await attempts.reserve(
            attempt.pair, settings.sign_in_delays(settings.sign_in_free_attempts)
        ),
    ]
    longest = max((wait for wait in waits if wait is not None), default=None)
    if longest is not None:
        seconds = max(1, math.ceil(longest.total_seconds()))
        raise ApiError(
            429,
            "too_many_attempts",
            "too many wrong passwords: wait, then try again",
            headers={"retry-after": str(seconds)},
        )
    return attempt


async def _good_password(scope: OrgScope, attempt: Attempt) -> None:
    await scope.sign_in_attempts.forget(attempt.pair)
    await scope.sign_in_attempts.take_back(attempt.address)


async def _wrong_password(
    scope: OrgScope, found: Services, request: Request, user: records.User
) -> None:
    log = audit.Audit.of(scope, found.ids, request)
    await log.record(("system", None), "sign in failed", ("user", user.id))


@router.post(
    "/login",
    dependencies=[params.Depends(Anyone())],
    responses={
        401: {"description": "Wrong email address or password"},
        429: {"description": "Too many wrong passwords: wait for `Retry-After` seconds"},
    },
)
async def sign_in(
    body: SignIn, request: Request, opened: Connection, found: ServicesDep
) -> Response:
    """Start a session. The cookie is set, and the CSRF token is in the answer.

    Wrong passwords for one email from one address make each next try wait longer, as do
    many from one address. The account is never locked.
    """
    passwords, password = found.passwords, body.password.get_secret_value()
    email = body.email.strip().lower()
    org = await lookups.the_organization(opened)
    row = await lookups.user_by_email(opened, email)
    if org is None:
        # Nothing to sign in to yet, so nothing to count. It still costs one check.
        await anyio.to_thread.run_sync(_password_matches, passwords, None, password)
        return _failed()
    scope, now = OrgScope(opened, org), datetime.now(UTC)
    attempt = await _start_attempt(scope, found, request, email)
    stored = None if row is None else row[1].password_hash
    matches = await anyio.to_thread.run_sync(_password_matches, passwords, stored, password)
    if row is None:
        return _failed()
    user = row[1]
    if not matches:
        await _wrong_password(scope, found, request, user)
        return _failed()
    await _good_password(scope, attempt)
    if user.disabled_at is not None:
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
    log = audit.Audit.of(scope, found.ids, request)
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
    log = audit.Audit.of(scope, found.ids, request)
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
    responses={
        403: {"description": "The current password is wrong"},
        429: {"description": "Too many wrong passwords: wait for `Retry-After` seconds"},
    },
)
async def change_password(
    body: PasswordChange, caller: Caller, request: Request, opened: Connection, found: ServicesDep
) -> Response:
    """Set your own password. Every one of your sessions ends, this one too: sign in again.

    A wrong current password makes the next try wait, as at sign-in.
    """
    if caller.actor_type != "user":
        raise ApiError(400, "not_a_user", "admin tokens have no password")
    scope = OrgScope(opened, caller.org)
    user = await scope.users.get(caller.actor_id)
    if user is None:
        raise ApiError(404, "not_found", "no such user")
    # Counted as at sign-in, so that a session is no way round the waits.
    attempt = await _start_attempt(scope, found, request, user.email)
    passwords = found.passwords
    current = body.current_password.get_secret_value()
    if not await anyio.to_thread.run_sync(
        _password_matches, passwords, user.password_hash, current
    ):
        await _wrong_password(scope, found, request, user)
        return error_response(403, "wrong_password", "the current password is wrong")
    await _good_password(scope, attempt)
    newer = await anyio.to_thread.run_sync(passwords.hash, body.new_password.get_secret_value())
    await scope.users.signed_in(user.id, password_hash=newer)
    await scope.sessions.end_all(user.id)
    log = audit.Audit.of(scope, found.ids, request)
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
