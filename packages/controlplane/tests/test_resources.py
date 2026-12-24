"""The organisation, users, teams, members and projects, beyond who may call them."""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING

import pytest

from tallygate.controlplane.context import CSRF_HEADER
from tallygate.store import records

if TYPE_CHECKING:
    import httpx2
    from sqlalchemy.ext.asyncio import AsyncConnection

    from .conftest import Seed, World

pytestmark = [pytest.mark.integration, pytest.mark.anyio]

V1 = "/admin/v1"


async def sign_in(client: httpx2.AsyncClient, email: str, password: str) -> dict[str, str]:
    answer = await client.post(f"{V1}/auth/login", json={"email": email, "password": password})
    assert answer.status_code == 200, answer.text
    cookie = answer.headers["set-cookie"].split(";")[0]
    client.cookies.clear()
    return {"cookie": cookie, CSRF_HEADER: answer.json()["csrfToken"]}


@pytest.fixture
async def admin(client: httpx2.AsyncClient, world: World) -> dict[str, str]:
    return await sign_in(client, world.admin.email, world.password)


async def test_teams_with_versions(client: httpx2.AsyncClient, admin: dict[str, str]) -> None:
    made = await client.post(
        f"{V1}/teams",
        headers=admin,
        json={"name": "ml", "spec": {"displayName": "ML", "labels": {"cost-centre": "42"}}},
    )
    assert made.status_code == 201, made.text
    team = made.json()
    assert (team["name"], team["version"], made.headers["etag"]) == ("ml", 1, '"1"')
    assert team["spec"] == {"displayName": "ML", "labels": {"cost-centre": "42"}}
    url = f"{V1}/teams/{team['id']}"

    clash = await client.post(f"{V1}/teams", headers=admin, json={"name": "ml", "spec": {}})
    assert (clash.status_code, clash.json()["error"]["type"]) == (409, "conflict")

    changed = await client.put(
        url, headers=admin | {"if-match": '"1"'}, json={"spec": {"displayName": "Learning"}}
    )
    assert (changed.status_code, changed.json()["version"]) == (200, 2)
    assert changed.json()["spec"] == {"displayName": "Learning", "labels": {}}
    for stale in ('"1"', 'W/"1"', "nonsense"):
        late = await client.put(url, headers=admin | {"if-match": stale}, json={"spec": {}})
        assert (late.status_code, late.json()["error"]["type"]) == (412, "version_conflict")
    assert (await client.get(url, headers=admin)).headers["etag"] == '"2"'

    unknown = await client.put(url, headers=admin, json={"spec": {"colour": "red"}})
    assert unknown.status_code == 422
    assert (await client.delete(url, headers=admin | {"if-match": '"2"'})).status_code == 204
    assert (await client.get(url, headers=admin)).status_code == 404


async def test_a_team_in_use_stays(
    client: httpx2.AsyncClient, admin: dict[str, str], world: World
) -> None:
    project = {"name": "app", "spec": {"team": world.team.name}}
    assert (await client.post(f"{V1}/projects", headers=admin, json=project)).status_code == 201
    answer = await client.delete(f"{V1}/teams/{world.team.id}", headers=admin)
    assert answer.json() == {
        "error": {"type": "conflict", "message": "other resources still use it"}
    }


async def test_lists_hold_only_what_you_can_see(
    client: httpx2.AsyncClient, world: World, seed: Seed, admin: dict[str, str]
) -> None:
    scope = seed.scope(world.org.id)
    other = await scope.teams.add(records.Team(id=seed.services.ids.new(), name="other"))
    for team in (world.team, other):
        await scope.projects.add(
            records.Project(id=seed.services.ids.new(), team_id=team.id, name=f"{team.name}-app")
        )
    password = secrets.token_urlsafe(16)
    user = await seed.user(world.org.id, "dev@acme.example", password=password)
    await scope.memberships.add(
        records.Membership(team_id=other.id, user_id=user.id, role="member")
    )
    dev = await sign_in(client, "dev@acme.example", password)

    teams = (await client.get(f"{V1}/teams", headers=dev)).json()
    assert [team["name"] for team in teams["items"]] == ["other"]
    projects = (await client.get(f"{V1}/projects", headers=dev)).json()
    assert [project["name"] for project in projects["items"]] == ["other-app"]
    mine = await client.get(f"{V1}/projects", headers=dev, params={"teamId": str(world.team.id)})
    assert mine.json()["items"] == []

    everything = (await client.get(f"{V1}/teams", headers=admin, params={"limit": 1})).json()
    assert len(everything["items"]) == 1
    rest = await client.get(
        f"{V1}/teams", headers=admin, params={"limit": 1, "cursor": everything["nextCursor"]}
    )
    assert rest.json()["items"][0]["name"] == "other"
    assert rest.json()["nextCursor"] is not None
    filtered = await client.get(
        f"{V1}/projects", headers=admin, params={"teamId": str(world.team.id)}
    )
    assert [project["name"] for project in filtered.json()["items"]] == ["search-app"]


async def test_members(
    client: httpx2.AsyncClient, world: World, seed: Seed, admin: dict[str, str]
) -> None:
    user = await seed.user(world.org.id, "ann@acme.example")
    url = f"{V1}/teams/{world.team.id}/members"
    added = await client.put(f"{url}/{user.id}", headers=admin, json={"role": "viewer"})
    assert added.json() == {
        "userId": str(user.id),
        "name": "Ann",
        "email": "ann@acme.example",
        "role": "viewer",
        "version": 1,
    }
    changed = await client.put(f"{url}/{user.id}", headers=admin, json={"role": "admin"})
    assert (changed.json()["role"], changed.json()["version"]) == ("admin", 2)
    assert [
        member["role"] for member in (await client.get(url, headers=admin)).json()["items"]
    ] == ["admin"]
    wrong = await client.put(f"{url}/{user.id}", headers=admin, json={"role": "owner"})
    assert wrong.status_code == 422
    nobody = await client.put(f"{url}/{world.team.id}", headers=admin, json={"role": "viewer"})
    assert nobody.status_code == 404
    assert (await client.delete(f"{url}/{user.id}", headers=admin)).status_code == 204
    assert (await client.delete(f"{url}/{user.id}", headers=admin)).status_code == 404
    assert (await client.get(url, headers=admin)).json()["items"] == []


async def test_users_and_passwords(
    client: httpx2.AsyncClient, world: World, admin: dict[str, str], connection: AsyncConnection
) -> None:
    password = secrets.token_urlsafe(16)
    made = await client.post(
        f"{V1}/users",
        headers=admin,
        json={"email": "Bo@ACME.example", "name": "Bo", "password": password},
    )
    assert made.status_code == 201, made.text
    user = made.json()
    assert (user["email"], user["hasPassword"], user["orgAdmin"]) == (
        "bo@acme.example",
        True,
        False,
    )
    short = await client.post(
        f"{V1}/users", headers=admin, json={"email": "c@acme.example", "name": "C", "password": "x"}
    )
    assert short.status_code == 422
    assert password not in short.text

    bo = await sign_in(client, "bo@acme.example", password)
    assert (await client.get(f"{V1}/auth/me", headers=bo)).status_code == 200
    url = f"{V1}/users/{user['id']}"
    newer = secrets.token_urlsafe(16)
    changed = await client.patch(url, headers=admin, json={"password": newer})
    assert changed.json()["version"] == 2
    assert (await client.get(f"{V1}/auth/me", headers=bo)).status_code == 401  # signed out
    bo = await sign_in(client, "bo@acme.example", newer)

    disabled = await client.patch(url, headers=admin, json={"disabled": True})
    assert disabled.json()["disabled"] is True
    assert (await client.get(f"{V1}/auth/me", headers=bo)).status_code == 401

    yourself = await client.patch(
        f"{V1}/users/{world.admin.id}", headers=admin, json={"orgAdmin": False}
    )
    assert (yourself.status_code, yourself.json()["error"]["type"]) == (409, "conflict")

    listed = (await client.get(f"{V1}/users", headers=admin)).json()["items"]
    assert {item["email"] for item in listed} == {world.admin.email, "bo@acme.example"}

    log = (await client.get(f"{V1}/audit-events", headers=admin)).json()["items"]
    changes = [event for event in log if event["action"] == "update user"]
    assert changes[0]["after"]["passwordChanged"] is True
    for event in log:
        for secret in (password, newer, "argon2"):
            assert secret not in str(event)


async def test_the_organisation(client: httpx2.AsyncClient, admin: dict[str, str]) -> None:
    got = await client.get(f"{V1}/org", headers=admin)
    assert (got.json()["name"], got.json()["slug"]) == ("Acme", "acme")
    changed = await client.patch(f"{V1}/org", headers=admin, json={"name": "Acme Ltd"})
    assert (changed.json()["name"], changed.headers["etag"]) == ("Acme Ltd", '"2"')
    stale = await client.patch(
        f"{V1}/org", headers=admin | {"if-match": '"1"'}, json={"name": "Acme"}
    )
    assert stale.status_code == 412


async def test_projects(
    client: httpx2.AsyncClient, world: World, seed: Seed, admin: dict[str, str]
) -> None:
    spec = {"team": world.team.name, "bodyLogging": {"mode": "metadata", "sampleRate": 0.5}}
    made = await client.post(f"{V1}/projects", headers=admin, json={"name": "app", "spec": spec})
    assert made.status_code == 201, made.text
    assert made.json()["spec"] == {
        "team": "search",
        "displayName": None,
        "bodyLogging": {"mode": "metadata", "sampleRate": 0.5, "ttlDays": 30},
    }
    url = f"{V1}/projects/{made.json()['id']}"
    unknown = await client.put(url, headers=admin, json={"spec": {"team": "nope"}})
    assert unknown.json()["error"] == {
        "type": "invalid_request",
        "message": "there is no team called 'nope'",
    }

    scope = seed.scope(world.org.id)
    other = await scope.teams.add(records.Team(id=seed.services.ids.new(), name="other"))
    password = secrets.token_urlsafe(16)
    lead = await seed.user(world.org.id, "lead@acme.example", password=password)
    await scope.memberships.add(
        records.Membership(team_id=world.team.id, user_id=lead.id, role="admin")
    )
    as_lead = await sign_in(client, "lead@acme.example", password)
    # An admin of one team cannot move a project into a team they are not in, and cannot tell
    # a team they are not in from one that does not exist.
    moved = await client.put(url, headers=as_lead, json={"spec": {"team": other.name}})
    missing = await client.put(url, headers=as_lead, json={"spec": {"team": "nope"}})
    assert moved.status_code == missing.status_code == 404
    assert moved.json() == missing.json()
    moved = await client.put(url, headers=admin, json={"spec": {"team": other.name}})
    assert moved.json()["spec"]["team"] == "other"
    assert (await client.get(url, headers=as_lead)).status_code == 404
