"""Signing in with a password, sessions, CSRF, lockout and admin tokens (ADR 0018)."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from argon2 import PasswordHasher
from sqlalchemy import select, update

from tallygate.config import tokens
from tallygate.controlplane.context import CSRF_HEADER, SESSION_COOKIE
from tallygate.store import schema
from tallygate.store.guard import ORG_OPTION
from tallygate.store.repositories import OrgScope

if TYPE_CHECKING:
    import httpx2
    from sqlalchemy.ext.asyncio import AsyncConnection

    from tallygate.controlplane.context import Services

    from .conftest import Seed, World

pytestmark = [pytest.mark.integration, pytest.mark.anyio]

LOGIN = "/admin/v1/auth/login"
LOGOUT = "/admin/v1/auth/logout"
ME = "/admin/v1/auth/me"
CHANGE_PASSWORD = "/admin/v1/auth/password"  # noqa: S105  A path, not a password.


async def sign_in(client: httpx2.AsyncClient, email: str, password: str) -> httpx2.Response:
    return await client.post(LOGIN, json={"email": email, "password": password})


async def audit_actions(connection: AsyncConnection, world: World) -> list[str]:
    return [event.action for event in await OrgScope(connection, world.org.id).audit_log.list()]


async def test_signing_in_starts_a_session(
    client: httpx2.AsyncClient, world: World, connection: AsyncConnection
) -> None:
    answer = await sign_in(client, "Admin@ACME.example", world.password)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert (body["actorType"], body["id"], body["orgAdmin"]) == ("user", str(world.admin.id), True)
    cookie = answer.headers["set-cookie"]
    for part in ("HttpOnly", "Secure", "SameSite=strict", "Path=/admin", "Max-Age=28800"):
        assert part.lower() in cookie.lower(), part

    me = await client.get(ME)
    assert me.status_code == 200
    assert me.json()["csrfToken"] == body["csrfToken"]

    secret = client.cookies[SESSION_COOKIE].partition(".")[2]
    [stored] = (
        (
            await connection.execute(
                select(schema.sessions).where(schema.sessions.c.org_id == world.org.id),
                execution_options={ORG_OPTION: world.org.id},
            )
        )
        .mappings()
        .all()
    )
    assert secret.encode() not in stored["secret_hmac"]
    assert body["csrfToken"].encode() not in stored["csrf_hmac"]
    assert await audit_actions(connection, world) == ["sign in"]


@pytest.mark.parametrize("reason", ["wrong password", "unknown address", "disabled", "no password"])
async def test_every_failure_looks_the_same(
    client: httpx2.AsyncClient,
    world: World,
    connection: AsyncConnection,
    seed: Seed,
    reason: str,
) -> None:
    scope = OrgScope(connection, world.org.id)
    email, password = "admin@acme.example", world.password
    if reason == "wrong password":
        password = secrets.token_urlsafe(16)
    elif reason == "unknown address":
        email = "nobody@acme.example"
    elif reason == "disabled":
        await scope.users.update(world.admin.id, {"disabled_at": datetime.now(UTC)})
    else:
        email = "sso@acme.example"
        await seed.user(world.org.id, email)
    answer = await sign_in(client, email, password)
    assert answer.status_code == 401
    assert answer.json() == {
        "error": {"type": "sign_in_failed", "message": "wrong email address or password"}
    }
    assert "set-cookie" not in answer.headers


async def test_wrong_passwords_lock_the_account(
    client: httpx2.AsyncClient, world: World, connection: AsyncConnection
) -> None:
    wrong = secrets.token_urlsafe(16)
    for _ in range(5):
        assert (await sign_in(client, world.admin.email, wrong)).status_code == 401
    # Locked: even the right password is refused, and nothing more is counted.
    assert (await sign_in(client, world.admin.email, world.password)).status_code == 401
    scope = OrgScope(connection, world.org.id)
    locked = await scope.users.get(world.admin.id)
    assert locked is not None
    assert locked.failed_logins == 5
    assert locked.locked_until is not None
    assert await audit_actions(connection, world) == ["sign in failed"] * 5 + ["lock"]

    await connection.execute(
        update(schema.users)
        .where(schema.users.c.org_id == world.org.id, schema.users.c.id == world.admin.id)
        .values(locked_until=datetime.now(UTC) - timedelta(seconds=1)),
        execution_options={ORG_OPTION: world.org.id},
    )
    assert (await sign_in(client, world.admin.email, world.password)).status_code == 200
    unlocked = await scope.users.get(world.admin.id)
    assert unlocked is not None
    assert (unlocked.failed_logins, unlocked.locked_until) == (0, None)


async def test_a_good_password_resets_the_count(
    client: httpx2.AsyncClient, world: World, connection: AsyncConnection
) -> None:
    for _ in range(4):
        await sign_in(client, world.admin.email, secrets.token_urlsafe(16))
    assert (await sign_in(client, world.admin.email, world.password)).status_code == 200
    for _ in range(4):
        await sign_in(client, world.admin.email, secrets.token_urlsafe(16))
    assert (await sign_in(client, world.admin.email, world.password)).status_code == 200


async def test_an_old_hash_is_replaced(
    client: httpx2.AsyncClient, world: World, connection: AsyncConnection
) -> None:
    scope = OrgScope(connection, world.org.id)
    older = PasswordHasher(time_cost=2, memory_cost=8, parallelism=1).hash(world.password)
    await scope.users.update(world.admin.id, {"password_hash": older})
    assert (await sign_in(client, world.admin.email, world.password)).status_code == 200
    user = await scope.users.get(world.admin.id)
    assert user is not None
    assert user.password_hash not in (None, older)


async def test_changes_with_a_session_need_the_csrf_token(
    client: httpx2.AsyncClient, world: World
) -> None:
    csrf = (await sign_in(client, world.admin.email, world.password)).json()["csrfToken"]
    refused = await client.post(LOGOUT)
    assert refused.status_code == 403
    assert refused.json()["error"]["type"] == "csrf"
    assert (await client.post(LOGOUT, headers={CSRF_HEADER: "x" * 64})).status_code == 403
    assert (await client.post(LOGOUT, headers={CSRF_HEADER: csrf})).status_code == 204
    assert (await client.get(ME)).status_code == 401


async def test_a_session_ends(
    client: httpx2.AsyncClient, world: World, connection: AsyncConnection
) -> None:
    assert (await sign_in(client, world.admin.email, world.password)).status_code == 200
    assert (await client.get(ME)).status_code == 200
    await connection.execute(
        update(schema.sessions)
        .where(schema.sessions.c.org_id == world.org.id)
        .values(expires_at=datetime.now(UTC) - timedelta(seconds=1)),
        execution_options={ORG_OPTION: world.org.id},
    )
    assert (await client.get(ME)).status_code == 401


@pytest.mark.parametrize(
    "cookie",
    ["", "not-a-session", "00000000-0000-0000-0000-000000000000.secret", "{id}.wrong", "{id}"],
)
async def test_a_bad_cookie_is_refused(
    client: httpx2.AsyncClient, world: World, cookie: str
) -> None:
    assert (await sign_in(client, world.admin.email, world.password)).status_code == 200
    session_id = client.cookies[SESSION_COOKIE].partition(".")[0]
    client.cookies.clear()
    sent = {"cookie": f"{SESSION_COOKIE}={cookie.format(id=session_id)}"}
    assert (await client.get(ME, headers=sent)).status_code == 401


async def test_a_disabled_user_loses_their_session(
    client: httpx2.AsyncClient, world: World, connection: AsyncConnection
) -> None:
    assert (await sign_in(client, world.admin.email, world.password)).status_code == 200
    scope = OrgScope(connection, world.org.id)
    await scope.users.update(world.admin.id, {"disabled_at": datetime.now(UTC)})
    assert (await client.get(ME)).status_code == 401


async def test_changing_your_own_password(
    client: httpx2.AsyncClient, world: World, seed: Seed, connection: AsyncConnection
) -> None:
    other = await sign_in(client, world.admin.email, world.password)
    other_cookie = other.headers["set-cookie"].split(";")[0]
    client.cookies.clear()
    signed_in = await sign_in(client, world.admin.email, world.password)
    csrf = {CSRF_HEADER: signed_in.json()["csrfToken"]}
    new = secrets.token_urlsafe(16)

    wrong = await client.post(
        CHANGE_PASSWORD, headers=csrf, json={"currentPassword": "not it", "newPassword": new}
    )
    assert (wrong.status_code, wrong.json()["error"]["type"]) == (403, "wrong_password")
    short = await client.post(
        CHANGE_PASSWORD,
        headers=csrf,
        json={"currentPassword": world.password, "newPassword": "short"},
    )
    assert short.status_code == 422
    # The session that changes it ends with every other one.
    changed = await client.post(
        CHANGE_PASSWORD, headers=csrf, json={"currentPassword": world.password, "newPassword": new}
    )
    assert changed.status_code == 204, changed.text
    assert (await client.get(ME)).status_code == 401
    client.cookies.clear()
    assert (await client.get(ME, headers={"cookie": other_cookie})).status_code == 401
    assert (await sign_in(client, world.admin.email, world.password)).status_code == 401
    assert (await sign_in(client, world.admin.email, new)).status_code == 200
    assert "change password" in await audit_actions(connection, world)
    assert "sign in failed" in await audit_actions(connection, world)

    issued, _ = await seed.token(world.org.id)
    token = await client.post(
        CHANGE_PASSWORD,
        headers={"authorization": f"Bearer {issued.text}"},
        json={"currentPassword": "x", "newPassword": new},
    )
    assert (token.status_code, token.json()["error"]["type"]) == (400, "not_a_user")


async def test_changing_a_password_respects_the_lockout(
    client: httpx2.AsyncClient, world: World, services: Services
) -> None:
    signed_in = await sign_in(client, world.admin.email, world.password)
    csrf = {CSRF_HEADER: signed_in.json()["csrfToken"]}
    new = secrets.token_urlsafe(16)
    for _ in range(services.settings.lock_after):
        wrong = await client.post(
            CHANGE_PASSWORD, headers=csrf, json={"currentPassword": "not it", "newPassword": new}
        )
        assert wrong.status_code == 403
    right = await client.post(
        CHANGE_PASSWORD, headers=csrf, json={"currentPassword": world.password, "newPassword": new}
    )
    assert right.status_code == 403
    assert (await sign_in(client, world.admin.email, world.password)).status_code == 401


async def test_admin_tokens(client: httpx2.AsyncClient, world: World, seed: Seed) -> None:
    issued, token = await seed.token(world.org.id)
    bearer = {"authorization": f"Bearer {issued.text}"}
    me = await client.get(ME, headers=bearer)
    assert me.status_code == 200
    assert me.json() | {"id": None} == {
        "actorType": "admin_token",
        "id": None,
        "name": "ci",
        "email": None,
        "orgAdmin": True,
        "teams": [],
        "csrfToken": None,
    }
    # No CSRF token needed, and there is no session to end.
    out = await client.post(LOGOUT, headers=bearer)
    assert (out.status_code, out.json()["error"]["type"]) == (400, "not_a_session")

    team_issued, _ = await seed.token(world.org.id, role="viewer", team_id=world.team.id)
    team_me = await client.get(ME, headers={"authorization": f"Bearer {team_issued.text}"})
    assert team_me.json()["teams"] == [{"teamId": str(world.team.id), "role": "viewer"}]
    assert me.json()["id"] == str(token.id)


@pytest.mark.parametrize("problem", ["revoked", "expired", "wrong secret", "malformed", "basic"])
async def test_bad_admin_tokens_are_refused(
    client: httpx2.AsyncClient, world: World, seed: Seed, problem: str
) -> None:
    past = datetime.now(UTC) - timedelta(seconds=1)
    issued, _ = await seed.token(
        world.org.id,
        revoked_at=past if problem == "revoked" else None,
        expires_at=past if problem == "expired" else None,
    )
    text = f"Bearer {issued.text}"
    if problem == "wrong secret":
        text = f"Bearer tg-admin-{issued.prefix}_{tokens.random_text()}"
    elif problem == "malformed":
        text = "Bearer tg-admin-nonsense"
    elif problem == "basic":
        text = f"Basic {issued.text}"
    answer = await client.get(ME, headers={"authorization": text})
    assert answer.status_code == 401
    assert answer.json()["error"]["type"] == "unauthenticated"


async def test_nobody_signed_in(client: httpx2.AsyncClient, world: World) -> None:
    assert (await client.get(ME)).status_code == 401
    assert (await client.post(LOGOUT)).status_code == 401


async def test_invalid_requests_are_described(client: httpx2.AsyncClient) -> None:
    answer = await client.post(LOGIN, json={"email": "a@b.c"})
    assert answer.status_code == 422
    assert answer.json()["error"]["type"] == "invalid_request"
    assert "password" in answer.json()["error"]["message"]


async def test_unknown_paths_answer_in_the_same_shape(client: httpx2.AsyncClient) -> None:
    answer = await client.get("/admin/v1/nothing-here")
    assert answer.status_code == 404
    assert answer.json()["error"]["type"] == "http_error"
