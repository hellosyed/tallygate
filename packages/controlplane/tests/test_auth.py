"""Signing in with a password, sessions, CSRF, lockout and admin tokens (ADR 0018)."""

from __future__ import annotations

import secrets
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import httpx2
import pytest
from argon2 import PasswordHasher
from sqlalchemy import func, select, update

from tallygate.config import tokens
from tallygate.controlplane.app import create_app
from tallygate.controlplane.context import CSRF_HEADER, SESSION_COOKIE
from tallygate.store import schema
from tallygate.store.guard import ORG_OPTION
from tallygate.store.repositories import OrgScope

from .conftest import BASE_URL, settings

if TYPE_CHECKING:
    from fastapi import FastAPI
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


async def waits(connection: AsyncConnection, world: World) -> list[tuple[int, float]]:
    """The failures and seconds to wait of every count, longest wait first."""
    table = schema.sign_in_attempts
    statement = select(
        table.c.failures,
        func.extract("epoch", table.c.next_attempt_at - func.clock_timestamp()),
    ).where(table.c.org_id == world.org.id)
    rows = await connection.execute(statement, execution_options={ORG_OPTION: world.org.id})
    return sorted(((n, round(float(w))) for n, w in rows), key=lambda r: -r[1])


async def wait_over(connection: AsyncConnection, world: World) -> None:
    """As if every wait had passed."""
    await connection.execute(
        update(schema.sign_in_attempts)
        .where(schema.sign_in_attempts.c.org_id == world.org.id)
        .values(next_attempt_at=func.now()),
        execution_options={ORG_OPTION: world.org.id},
    )


@pytest.mark.parametrize("known", [True, False])
async def test_wrong_passwords_wait_longer_and_longer(
    client: httpx2.AsyncClient, world: World, connection: AsyncConnection, known: bool
) -> None:
    """The same for an email the organisation has and one it does not."""
    email = world.admin.email if known else "nobody@acme.example"
    wrong = secrets.token_urlsafe(16)
    for _ in range(5):
        assert (await sign_in(client, email, wrong)).status_code == 401
    assert (await waits(connection, world))[0] == (5, 0)
    assert (await sign_in(client, email, wrong)).status_code == 401
    assert (await waits(connection, world))[0] == (6, 1)

    # Even the right password waits, and a refused try is not counted.
    refused = await sign_in(client, email, world.password)
    assert refused.status_code == 429
    assert refused.headers["retry-after"] == "1"
    assert refused.json() == {
        "error": {
            "type": "too_many_attempts",
            "message": "too many wrong passwords: wait, then try again",
        }
    }
    assert (await waits(connection, world))[0] == (6, 1)

    for failures, wait in ((7, 2), (8, 4), (9, 8)):
        await wait_over(connection, world)
        assert (await sign_in(client, email, wrong)).status_code == 401
        assert (await waits(connection, world))[0] == (failures, wait)

    await wait_over(connection, world)
    if known:
        assert (await sign_in(client, email, world.password)).status_code == 200
        # The email and address start over. The address alone keeps its failures.
        assert await waits(connection, world) == [(9, 0)]
        assert await audit_actions(connection, world) == ["sign in failed"] * 9 + ["sign in"]
    else:
        assert (await sign_in(client, email, world.password)).status_code == 401
        assert await audit_actions(connection, world) == []


async def test_failures_from_one_address_do_not_hold_up_another(
    app: FastAPI, client: httpx2.AsyncClient, world: World
) -> None:
    wrong = secrets.token_urlsafe(16)
    for _ in range(6):
        await sign_in(client, world.admin.email, wrong)
    assert (await sign_in(client, world.admin.email, world.password)).status_code == 429
    elsewhere = httpx2.ASGITransport(app=app, client=("192.0.2.7", 4321))
    async with httpx2.AsyncClient(transport=elsewhere, base_url=BASE_URL) as other:
        assert (await sign_in(other, world.admin.email, world.password)).status_code == 200


async def test_many_emails_from_one_address_wait_too(
    services: Services, world: World, connection: AsyncConnection
) -> None:
    few = replace(services, settings=settings(sign_in_address_free_attempts=3))
    transport = httpx2.ASGITransport(app=create_app(few))
    async with httpx2.AsyncClient(transport=transport, base_url=BASE_URL) as client:
        for n in range(4):
            answer = await sign_in(client, f"guess{n}@acme.example", "wrong")
            assert answer.status_code == 401
        assert (await sign_in(client, world.admin.email, world.password)).status_code == 429


async def test_a_proxy_is_trusted_only_when_configured(
    services: Services, world: World, connection: AsyncConnection
) -> None:
    trusting = replace(services, settings=settings(trusted_proxies=["127.0.0.0/8"]))
    transport = httpx2.ASGITransport(app=create_app(trusting))
    wrong = secrets.token_urlsafe(16)
    async with httpx2.AsyncClient(transport=transport, base_url=BASE_URL) as client:
        guesser = {"x-forwarded-for": "198.51.100.9"}
        for _ in range(6):
            await client.post(
                LOGIN, headers=guesser, json={"email": world.admin.email, "password": wrong}
            )
        refused = await client.post(
            LOGIN, headers=guesser, json={"email": world.admin.email, "password": world.password}
        )
        assert refused.status_code == 429
        # Behind the same proxy, another client is someone else.
        other = {"x-forwarded-for": "203.0.113.4"}
        answer = await client.post(
            LOGIN, headers=other, json={"email": world.admin.email, "password": world.password}
        )
        assert answer.status_code == 200
    events = await OrgScope(connection, world.org.id).audit_log.list()
    assert {str(event.ip) for event in events} == {"198.51.100.9", "203.0.113.4"}


async def test_a_forwarded_address_is_ignored_by_default(
    client: httpx2.AsyncClient, world: World
) -> None:
    wrong = secrets.token_urlsafe(16)
    for n in range(6):
        await client.post(
            LOGIN,
            headers={"x-forwarded-for": f"198.51.100.{n}"},
            json={"email": world.admin.email, "password": wrong},
        )
    answer = await client.post(
        LOGIN,
        headers={"x-forwarded-for": "203.0.113.4"},
        json={"email": world.admin.email, "password": world.password},
    )
    assert answer.status_code == 429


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


async def test_changing_a_password_waits_like_signing_in(
    client: httpx2.AsyncClient, world: World, services: Services
) -> None:
    signed_in = await sign_in(client, world.admin.email, world.password)
    csrf = {CSRF_HEADER: signed_in.json()["csrfToken"]}
    new = secrets.token_urlsafe(16)
    for _ in range(services.settings.sign_in_free_attempts + 1):
        wrong = await client.post(
            CHANGE_PASSWORD, headers=csrf, json={"currentPassword": "not it", "newPassword": new}
        )
        assert wrong.status_code == 403
    right = await client.post(
        CHANGE_PASSWORD, headers=csrf, json={"currentPassword": world.password, "newPassword": new}
    )
    assert right.status_code == 429
    # A session is no way round the wait: signing in from here waits too.
    assert (await sign_in(client, world.admin.email, world.password)).status_code == 429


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
