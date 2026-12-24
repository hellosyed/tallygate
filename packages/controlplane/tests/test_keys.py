"""Gateway keys and admin tokens: shown once, stored as HMACs, rotated with a grace period."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from tallygate.config import tokens
from tallygate.store import records, schema
from tallygate.store.guard import ORG_OPTION

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import httpx2
    from sqlalchemy.ext.asyncio import AsyncConnection

    from .conftest import Recorder, Seed, World

pytestmark = [pytest.mark.integration, pytest.mark.anyio]

V1 = "/admin/v1"


@pytest.fixture
async def project(world: World, seed: Seed) -> records.Project:
    return await seed.scope(world.org.id).projects.add(
        records.Project(id=seed.services.ids.new(), team_id=world.team.id, name="app")
    )


@pytest.fixture
def stored_rows(connection: AsyncConnection, world: World) -> Callable[[], Awaitable[str]]:
    """Every row of the organisation's keys, tokens and audit log, as text."""

    async def read() -> str:
        text = []
        for table in (schema.api_keys, schema.admin_tokens, schema.audit_events):
            statement = select(table).where(table.c.org_id == world.org.id)
            options = {ORG_OPTION: world.org.id}
            result = await connection.execute(statement, execution_options=options)
            text += [str(dict(row)) for row in result.mappings()]
        return "\n".join(text)

    return read


def forms(secret: str) -> list[str]:
    raw = secret.encode()
    return [secret, raw.hex(), base64.b64encode(raw).decode(), repr(raw)]


async def test_a_key_is_shown_once(
    recorded: httpx2.AsyncClient,
    recorder: Recorder,
    signed_in_admin: dict[str, str],
    project: records.Project,
    stored_rows: Callable[[], Awaitable[str]],
) -> None:
    made = await recorded.post(
        f"{V1}/keys",
        headers=signed_in_admin,
        json={
            "projectId": str(project.id),
            "name": "checkout",
            "allowedRoutes": ["gpt-4o"],
            "ipAllowlist": ["10.0.0.0/8", "2001:db8::/32"],
        },
    )
    assert made.status_code == 201, made.text
    assert made.headers["cache-control"] == "no-store"
    body = made.json()
    text = body["secret"]
    prefix, secret = tokens.parse("gateway key", text) or ("", "")
    assert prefix == body["key"]["prefix"]
    assert body["key"]["scopes"] == ["chat", "embeddings", "models:read"]
    assert body["key"]["ipAllowlist"] == ["10.0.0.0/8", "2001:db8::/32"]
    assert body["key"]["state"] == "active"
    key_url = f"{V1}/keys/{body['key']['id']}"

    await recorded.get(key_url, headers=signed_in_admin)
    await recorded.get(f"{V1}/keys", headers=signed_in_admin)
    await recorded.patch(key_url, headers=signed_in_admin, json={"name": "checkout-web"})
    await recorded.get(f"{V1}/audit-events", headers=signed_in_admin)
    assert recorder.count(text) == 1
    for form in forms(secret)[1:]:
        assert recorder.count(form) == 0

    rows = await stored_rows()
    for form in forms(secret):
        assert form not in rows


async def test_rotation_keeps_the_old_key_for_a_while(
    recorded: httpx2.AsyncClient,
    recorder: Recorder,
    signed_in_admin: dict[str, str],
    project: records.Project,
) -> None:
    made = (
        await recorded.post(
            f"{V1}/keys",
            headers=signed_in_admin,
            json={"projectId": str(project.id), "name": "batch", "scopes": ["embeddings"]},
        )
    ).json()
    old_url = f"{V1}/keys/{made['key']['id']}"
    before = datetime.now(UTC)
    rotated = await recorded.post(
        f"{old_url}/rotate", headers=signed_in_admin, json={"graceHours": 2}
    )
    assert rotated.status_code == 201, rotated.text
    new = rotated.json()
    assert new["secret"] != made["secret"]
    assert new["key"]["rotatedFromId"] == made["key"]["id"]
    assert (new["key"]["name"], new["key"]["scopes"]) == ("batch", ["embeddings"])
    old = (await recorded.get(old_url, headers=signed_in_admin)).json()
    expires = datetime.fromisoformat(old["expiresAt"])
    assert before + timedelta(hours=2) <= expires <= datetime.now(UTC) + timedelta(hours=2)
    assert old["state"] == "active"

    default = await recorded.post(
        f"{V1}/keys/{new['key']['id']}/rotate", headers=signed_in_admin, json={}
    )
    newest = (await recorded.get(f"{V1}/keys/{new['key']['id']}", headers=signed_in_admin)).json()
    assert datetime.fromisoformat(newest["expiresAt"]) >= before + timedelta(hours=23)
    for secret in (made["secret"], new["secret"], default.json()["secret"]):
        assert recorder.count(secret) == 1

    # A key that has been rotated already would hand out a key that dies with its grace period.
    twice = await recorded.post(f"{old_url}/rotate", headers=signed_in_admin, json={})
    assert (twice.status_code, twice.json()["error"]["type"]) == (409, "conflict")

    newest_url = f"{V1}/keys/{default.json()['key']['id']}"
    now = await recorded.post(
        f"{newest_url}/rotate", headers=signed_in_admin, json={"graceHours": 0}
    )
    assert now.status_code == 201
    assert (await recorded.get(newest_url, headers=signed_in_admin)).json()["state"] == "expired"
    last_url = f"{V1}/keys/{now.json()['key']['id']}"
    too_long = await recorded.post(
        f"{last_url}/rotate", headers=signed_in_admin, json={"graceHours": 10_000}
    )
    assert too_long.status_code == 422


async def test_an_expiry_keeps_its_place(
    recorded: httpx2.AsyncClient, signed_in_admin: dict[str, str], project: records.Project
) -> None:
    """Rotation never makes a key live longer than it was going to, and copies its expiry."""
    soon = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    made = await recorded.post(
        f"{V1}/keys",
        headers=signed_in_admin,
        json={"projectId": str(project.id), "name": "short", "expiresAt": soon},
    )
    url = f"{V1}/keys/{made.json()['key']['id']}"
    rotated = await recorded.post(f"{url}/rotate", headers=signed_in_admin, json={})
    assert rotated.json()["key"]["expiresAt"] == made.json()["key"]["expiresAt"]
    old = (await recorded.get(url, headers=signed_in_admin)).json()
    assert old["expiresAt"] == made.json()["key"]["expiresAt"]

    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    expired = await recorded.post(
        f"{V1}/keys",
        headers=signed_in_admin,
        json={"projectId": str(project.id), "name": "old", "expiresAt": past},
    )
    assert expired.json()["key"]["state"] == "expired"
    refused = await recorded.post(
        f"{V1}/keys/{expired.json()['key']['id']}/rotate", headers=signed_in_admin, json={}
    )
    assert refused.json()["error"]["message"] == "the key is expired, so it cannot be rotated"
    naive = await recorded.post(
        f"{V1}/keys",
        headers=signed_in_admin,
        json={"projectId": str(project.id), "name": "n", "expiresAt": "2099-01-01T00:00:00"},
    )
    assert naive.status_code == 422


async def test_revoking_and_changing_a_key(
    recorded: httpx2.AsyncClient, signed_in_admin: dict[str, str], project: records.Project
) -> None:
    made = (
        await recorded.post(
            f"{V1}/keys",
            headers=signed_in_admin,
            json={
                "projectId": str(project.id),
                "name": "web",
                "expiresAt": "2099-01-01T00:00:00Z",
            },
        )
    ).json()
    url = f"{V1}/keys/{made['key']['id']}"
    changed = await recorded.patch(
        url,
        headers=signed_in_admin | {"if-match": '"1"'},
        json={"expiresAt": None, "ipAllowlist": ["192.0.2.1/32"], "name": None},
    )
    assert changed.status_code == 200, changed.text
    key = changed.json()
    assert (key["name"], key["expiresAt"], key["ipAllowlist"]) == ("web", None, ["192.0.2.1/32"])
    for bad in (["not an address"], ["10.0.0.1/8"]):
        wrong = await recorded.patch(url, headers=signed_in_admin, json={"ipAllowlist": bad})
        assert wrong.status_code == 422, bad
    assert (
        await recorded.patch(url, headers=signed_in_admin, json={"scopes": []})
    ).status_code == 422
    assert (
        await recorded.patch(url, headers=signed_in_admin, json={"scopes": ["admin"]})
    ).status_code == 422

    revoked = await recorded.post(f"{url}/revoke", headers=signed_in_admin)
    assert revoked.json()["state"] == "revoked"
    again = await recorded.post(f"{url}/revoke", headers=signed_in_admin)
    assert again.json()["revokedAt"] == revoked.json()["revokedAt"]
    rotate = await recorded.post(f"{url}/rotate", headers=signed_in_admin, json={})
    assert (rotate.status_code, rotate.json()["error"]["type"]) == (409, "conflict")

    elsewhere = await recorded.post(
        f"{V1}/keys", headers=signed_in_admin, json={"projectId": made["key"]["id"], "name": "x"}
    )
    assert elsewhere.status_code == 404
    listed = await recorded.get(
        f"{V1}/keys", headers=signed_in_admin, params={"projectId": str(project.id)}
    )
    assert [item["id"] for item in listed.json()["items"]] == [made["key"]["id"]]


async def test_admin_tokens(
    recorded: httpx2.AsyncClient,
    recorder: Recorder,
    signed_in_admin: dict[str, str],
    world: World,
    stored_rows: Callable[[], Awaitable[str]],
) -> None:
    made = await recorded.post(
        f"{V1}/admin-tokens",
        headers=signed_in_admin,
        json={"name": "deploy", "role": "viewer", "team": world.team.name},
    )
    assert made.status_code == 201, made.text
    body = made.json()
    assert (body["token"]["role"], body["token"]["teamId"]) == ("viewer", str(world.team.id))
    bearer = {"authorization": f"Bearer {body['secret']}"}
    me = (await recorded.get(f"{V1}/auth/me", headers=bearer)).json()
    assert me["teams"] == [{"teamId": str(world.team.id), "role": "viewer"}]
    assert (await recorded.get(f"{V1}/admin-tokens", headers=bearer)).status_code == 403

    url = f"{V1}/admin-tokens/{body['token']['id']}"
    assert (await recorded.post(f"{url}/revoke", headers=signed_in_admin)).json()[
        "state"
    ] == "revoked"
    assert (await recorded.get(f"{V1}/auth/me", headers=bearer)).status_code == 401
    assert recorder.count(body["secret"]) == 1
    _, secret = tokens.parse("admin token", body["secret"]) or ("", "")
    rows = await stored_rows()
    for form in forms(secret):
        assert form not in rows

    for wrong in (
        {"name": "x", "role": "org_admin", "team": world.team.name},
        {"name": "x", "role": "viewer"},
        {"name": "x", "role": "owner"},
    ):
        answer = await recorded.post(f"{V1}/admin-tokens", headers=signed_in_admin, json=wrong)
        assert answer.status_code == 422, wrong
    unknown = await recorded.post(
        f"{V1}/admin-tokens",
        headers=signed_in_admin,
        json={"name": "x", "role": "viewer", "team": "nope"},
    )
    assert unknown.json()["error"]["message"] == "there is no team called 'nope'"
