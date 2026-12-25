"""Routes, policies, rate limits and budgets, beyond who may call them."""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING

import pytest

from tallygate.config import tokens
from tallygate.controlplane.context import CSRF_HEADER
from tallygate.store import records

if TYPE_CHECKING:
    import httpx2

    from .conftest import Seed, World

pytestmark = [pytest.mark.integration, pytest.mark.anyio]

V1 = "/admin/v1"
DEPLOYMENT = {
    "provider": "fake",
    "upstreamModel": "small",
    "capabilities": ["chat"],
    "maxOutputTokens": 1000,
    "pricing": {"inputUsdPerMillion": 1, "outputUsdPerMillion": 2},
}


async def sign_in(client: httpx2.AsyncClient, email: str, password: str) -> dict[str, str]:
    answer = await client.post(f"{V1}/auth/login", json={"email": email, "password": password})
    assert answer.status_code == 200, answer.text
    cookie = answer.headers["set-cookie"].split(";")[0]
    client.cookies.clear()
    return {"cookie": cookie, CSRF_HEADER: answer.json()["csrfToken"]}


@pytest.fixture
async def admin(client: httpx2.AsyncClient, world: World) -> dict[str, str]:
    headers = await sign_in(client, world.admin.email, world.password)
    provider = {"name": "fake", "spec": {"type": "fake", "baseUrl": "http://fake.test"}}
    assert (await client.post(f"{V1}/providers", headers=headers, json=provider)).status_code == 201
    for name in ("small", "large"):
        spec = DEPLOYMENT | {"upstreamModel": name}
        made = await client.post(
            f"{V1}/deployments", headers=headers, json={"name": name, "spec": spec}
        )
        assert made.status_code == 201, made.text
    return headers


async def test_routes(client: httpx2.AsyncClient, admin: dict[str, str]) -> None:
    spec = {
        "strategy": "weighted",
        "targets": [{"deployment": "large", "weight": 3}, {"deployment": "small"}],
        "retry": {"maxAttempts": 2, "retryOn": ["timeout"]},
        "timeouts": {"totalMs": 60_000, "firstByteMs": 10_000, "idleMs": 10_000},
    }
    made = await client.post(f"{V1}/routes", headers=admin, json={"name": "chat", "spec": spec})
    assert made.status_code == 201, made.text
    route = made.json()
    assert [t["deployment"] for t in route["spec"]["targets"]] == ["large", "small"]
    assert route["spec"]["targets"][0]["weight"] == 3
    assert route["spec"]["retry"]["retryOn"] == ["timeout"]
    url = f"{V1}/routes/{route['id']}"

    stale = await client.put(
        url,
        headers=admin | {"if-match": '"9"'},
        json={"spec": {"targets": [{"deployment": "small"}]}},
    )
    assert stale.status_code == 412
    unchanged = (await client.get(url, headers=admin)).json()
    assert [t["deployment"] for t in unchanged["spec"]["targets"]] == ["large", "small"]

    wrong: object
    for wrong in (
        {"targets": []},
        {"targets": [{"deployment": "small"}, {"deployment": "small"}]},
        {"targets": [{"deployment": "missing"}]},
    ):
        answer = await client.put(url, headers=admin, json={"spec": wrong})
        assert answer.status_code == 422, wrong

    deployments = (await client.get(f"{V1}/deployments", headers=admin)).json()["items"]
    large = next(item for item in deployments if item["name"] == "large")
    targeted = await client.delete(f"{V1}/deployments/{large['id']}", headers=admin)
    assert targeted.status_code == 409
    moved = await client.put(
        url, headers=admin, json={"spec": {"targets": [{"deployment": "small"}]}}
    )
    assert moved.json()["version"] == 2
    assert (
        await client.delete(f"{V1}/deployments/{large['id']}", headers=admin)
    ).status_code == 204


async def test_resolving_a_route_shows_its_order(
    client: httpx2.AsyncClient, admin: dict[str, str]
) -> None:
    spare = DEPLOYMENT | {"upstreamModel": "spare", "enabled": False}
    off = {"name": "off", "spec": spare}
    made = await client.post(f"{V1}/deployments", headers=admin, json=off)
    assert made.status_code == 201, made.text
    targets = [
        {"deployment": "small", "priority": 2, "weight": 1},
        {"deployment": "off", "priority": 1, "weight": 5},
        {"deployment": "large", "priority": 2, "weight": 3},
    ]
    spec: dict[str, object] = {"targets": targets, "retry": {"maxAttempts": 2}}
    route = {"name": "chat", "spec": spec}
    assert (await client.post(f"{V1}/routes", headers=admin, json=route)).status_code == 201

    resolved = await client.post(f"{V1}/routes/chat/resolve", headers=admin)
    assert resolved.status_code == 200, resolved.text
    answer = resolved.json()
    # Equal priorities in the order listed; the disabled deployment is not tried.
    assert [(t["deployment"], t["priority"]) for t in answer["targets"]] == [
        ("small", 2),
        ("large", 2),
    ]
    assert answer["targets"][0] | {"weight": 0} == {
        "deployment": "small",
        "provider": "fake",
        "upstreamModel": "small",
        "priority": 2,
        "weight": 0,
    }
    assert answer["disabled"] == ["off"]
    assert answer["enabled"] is True
    assert answer["retry"]["maxAttempts"] == 2
    assert answer["timeouts"]["totalMs"] == 300_000
    assert "not included" in answer["breakers"]

    routes = (await client.get(f"{V1}/routes", headers=admin)).json()["items"]
    weighted = {"spec": spec | {"strategy": "weighted"}}
    changed = await client.put(f"{V1}/routes/{routes[0]['id']}", headers=admin, json=weighted)
    assert changed.status_code == 200, changed.text
    for _ in range(3):
        answer = (await client.post(f"{V1}/routes/chat/resolve", headers=admin)).json()
        assert [t["deployment"] for t in answer["targets"]] == ["large", "small"], "by weight"

    missing = await client.post(f"{V1}/routes/nope/resolve", headers=admin)
    assert missing.status_code == 404
    assert missing.json()["error"]["type"] == "not_found"


async def test_limits_and_budgets(
    client: httpx2.AsyncClient, admin: dict[str, str], world: World, seed: Seed
) -> None:
    scope = seed.scope(world.org.id)
    project = await scope.projects.add(
        records.Project(id=seed.services.ids.new(), team_id=world.team.id, name="app")
    )
    issued = tokens.issue("gateway key")
    await scope.api_keys.add(
        records.ApiKey(
            id=seed.services.ids.new(),
            project_id=project.id,
            name="app",
            prefix=issued.prefix,
            secret_hmac=seed.services.pepper.digest("gateway key", issued.secret),
        )
    )
    route = {"name": "chat", "spec": {"targets": [{"deployment": "small"}]}}
    assert (await client.post(f"{V1}/routes", headers=admin, json=route)).status_code == 201

    on_key = {
        "scope": {"key": issued.prefix},
        "route": "chat",
        "inputTokensPerMinute": 10_000,
        "onStoreFailure": "fail_closed",
    }
    limited = await client.post(
        f"{V1}/rate-limits", headers=admin, json={"name": "app-key", "spec": on_key}
    )
    assert limited.status_code == 201, limited.text
    assert limited.json()["spec"] == on_key | {
        "requestsPerMinute": None,
        "outputTokensPerMinute": None,
        "maxConcurrent": None,
    }
    wrong: object
    for wrong in (
        {"scope": {"team": world.team.name}},
        {"scope": {"route": "chat"}, "route": "chat", "maxConcurrent": 1},
        {"scope": {"key": "AAAAAAAA"}, "maxConcurrent": 1},
        {"scope": {"team": world.team.name}, "route": "nope", "maxConcurrent": 1},
    ):
        answer = await client.post(
            f"{V1}/rate-limits", headers=admin, json={"name": "x", "spec": wrong}
        )
        assert answer.status_code == 422, wrong

    budget = {
        "scope": {"project": "app"},
        "period": "week",
        "limitUsd": "25.5",
        "alertAt": [90],
        "timezone": "Europe/Oslo",
    }
    made = await client.post(f"{V1}/budgets", headers=admin, json={"name": "app", "spec": budget})
    assert made.status_code == 201, made.text
    assert made.json()["spec"]["limitUsd"] == "25.5"
    assert made.json()["spec"]["alertAt"] == [90]

    # What a limit or budget applies to cannot be deleted from under it.
    answer = await client.delete(f"{V1}/projects/{project.id}", headers=admin)
    assert answer.json()["error"] == {
        "type": "conflict",
        "message": "rate limits, budgets or policies still apply to it",
    }
    routes = (await client.get(f"{V1}/routes", headers=admin)).json()["items"]
    in_use = await client.delete(f"{V1}/routes/{routes[0]['id']}", headers=admin)
    assert in_use.json()["error"]["message"] == "rate limits still count requests to it"


async def test_a_project_with_keys_stays(
    client: httpx2.AsyncClient, admin: dict[str, str], world: World, seed: Seed
) -> None:
    """A key cannot outlive its project, so neither can the limits on the key."""
    scope = seed.scope(world.org.id)
    project = await scope.projects.add(
        records.Project(id=seed.services.ids.new(), team_id=world.team.id, name="app")
    )
    issued = tokens.issue("gateway key")
    await scope.api_keys.add(
        records.ApiKey(
            id=seed.services.ids.new(),
            project_id=project.id,
            name="app",
            prefix=issued.prefix,
            secret_hmac=seed.services.pepper.digest("gateway key", issued.secret),
        )
    )
    spec = {"scope": {"key": issued.prefix}, "maxConcurrent": 1}
    made = await client.post(f"{V1}/rate-limits", headers=admin, json={"name": "k", "spec": spec})
    assert made.status_code == 201
    answer = await client.delete(f"{V1}/projects/{project.id}", headers=admin)
    assert (answer.status_code, answer.json()["error"]["type"]) == (409, "conflict")
    assert (await client.get(f"{V1}/rate-limits", headers=admin)).status_code == 200


async def test_a_team_admin_and_scopes(
    client: httpx2.AsyncClient, admin: dict[str, str], world: World, seed: Seed
) -> None:
    scope = seed.scope(world.org.id)
    other = await scope.teams.add(records.Team(id=seed.services.ids.new(), name="other"))
    hidden = await scope.projects.add(
        records.Project(id=seed.services.ids.new(), team_id=other.id, name="hidden")
    )
    password = secrets.token_urlsafe(16)
    lead = await seed.user(world.org.id, "lead@acme.example", password=password)
    await scope.memberships.add(
        records.Membership(team_id=world.team.id, user_id=lead.id, role="admin")
    )
    as_lead = await sign_in(client, "lead@acme.example", password)

    def limit_on(where: dict[str, object]) -> dict[str, object]:
        name = "-".join(str(value) for value in where.values()).lower()
        return {"name": f"on-{name}", "spec": {"scope": where, "maxConcurrent": 1}}

    mine = await client.post(
        f"{V1}/rate-limits", headers=as_lead, json=limit_on({"team": "search"})
    )
    assert mine.status_code == 201, mine.text
    org_wide = await client.post(f"{V1}/rate-limits", headers=as_lead, json=limit_on({"org": True}))
    assert org_wide.status_code == 403
    theirs = await client.post(
        f"{V1}/rate-limits", headers=as_lead, json=limit_on({"project": hidden.name})
    )
    missing = await client.post(
        f"{V1}/rate-limits", headers=as_lead, json=limit_on({"project": "missing"})
    )
    assert theirs.status_code == missing.status_code == 404
    assert theirs.json() == missing.json()

    moved = await client.put(
        f"{V1}/rate-limits/{mine.json()['id']}",
        headers=as_lead,
        json={"spec": {"scope": {"team": "other"}, "maxConcurrent": 1}},
    )
    assert moved.status_code == 404
    on_other = await client.post(
        f"{V1}/rate-limits", headers=admin, json=limit_on({"team": "other"})
    )
    assert on_other.status_code == 201
    listed = (await client.get(f"{V1}/rate-limits", headers=as_lead)).json()["items"]
    assert [item["id"] for item in listed] == [mine.json()["id"]]
    everything = (await client.get(f"{V1}/rate-limits", headers=admin)).json()["items"]
    assert len(everything) == 2


async def test_policies(client: httpx2.AsyncClient, admin: dict[str, str], world: World) -> None:
    spec = {
        "plugin": "pii",
        "config": {"action": "redact"},
        "order": 10,
        "bindings": [
            {"scope": {"org": True}},
            {"scope": {"team": world.team.name}, "enabled": False},
        ],
    }
    made = await client.post(f"{V1}/policies", headers=admin, json={"name": "pii", "spec": spec})
    assert made.status_code == 201, made.text
    bindings = made.json()["spec"]["bindings"]
    assert sorted(bindings, key=str) == sorted(
        [
            {"scope": {"org": True}, "enabled": True},
            {"scope": {"team": "search"}, "enabled": False},
        ],
        key=str,
    )
    twice = spec | {"bindings": [{"scope": {"org": True}}, {"scope": {"org": True}}]}
    duplicate = await client.put(
        f"{V1}/policies/{made.json()['id']}", headers=admin, json={"spec": twice}
    )
    assert duplicate.status_code == 422
    team = await client.delete(f"{V1}/teams/{world.team.id}", headers=admin)
    assert team.status_code == 409
    gone = await client.delete(f"{V1}/policies/{made.json()['id']}", headers=admin)
    assert gone.status_code == 204
    assert (await client.delete(f"{V1}/teams/{world.team.id}", headers=admin)).status_code == 204
