"""Every endpoint, called as every role, from inside and outside the owning team (ADR 0019).

The endpoints come from the app itself, so a new one without a rule, or without an entry in
`CALLS`, fails here. The expected answers are worked out from `ROLES` by `expected` below, which
does not use the code that enforces the rules.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

import httpx2
import pytest
from fastapi.routing import APIRoute, iter_route_contexts
from pydantic import SecretStr
from sqlalchemy import func, select

from tallygate.config import crypto, tokens
from tallygate.controlplane.app import create_app
from tallygate.controlplane.context import CSRF_HEADER, Services
from tallygate.controlplane.roles import (
    CATALOGUE,
    FILE_KINDS,
    ROLES,
    TEAM_KINDS,
    Access,
    Action,
    Allow,
    Anyone,
    Kind,
    Myself,
    allow,
)
from tallygate.store import records, schema
from tallygate.store.guard import ORG_OPTION

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from uuid import UUID

    from fastapi import FastAPI
    from fastapi.dependencies.models import Dependant
    from sqlalchemy.ext.asyncio import AsyncConnection

    from .conftest import Seed, World

from .conftest import BASE_URL, encodings, settings

CONFLICT = 409

pytestmark = [pytest.mark.integration, pytest.mark.anyio]

type Where = Literal["own team", "other team", "no team", "org"]


@dataclass(frozen=True)
class Who:
    """A caller in the matrix."""

    label: str
    headers: dict[str, str]
    org_admin: bool = False
    role: str | None = None
    where: Where = "no team"
    """Where the caller's role is, relative to the team that owns the resources."""


@dataclass(frozen=True)
class Call:
    """How to call one endpoint on a resource of team A, or of the organisation."""

    team: Literal["a"] | None
    body: Callable[[Cast], dict[str, object]] | None = None
    path: Callable[[Cast], dict[str, str]] | None = None
    listing: bool = False
    """A list, which everyone signed in may read: it holds only what they can see."""
    listed: Callable[[Cast], str] | None = None
    """For a list, the id of an item of team A, which only those who may read it see."""


@dataclass
class Cast:
    """Two teams and somebody in every role, signed in or with a token."""

    world: World
    team_a: records.Team
    team_b: records.Team
    empty_team: records.Team
    project: records.Project
    spare_project: records.Project
    loner: records.User
    viewer_of_a: records.User
    key: records.ApiKey
    token: records.AdminToken
    catalogue: Catalogue
    callers: list[Who]
    material: list[str]
    """Every secret made before the calls, and how it is stored: none may be in an answer."""


@dataclass
class Catalogue:
    """A credential, a provider that uses it and a deployment there, with a spare of each."""

    credential: records.Credential
    spare_credential: records.Credential
    provider: records.Provider
    spare_provider: records.Provider
    deployment: records.Deployment
    spare_deployment: records.Deployment
    secrets: list[str]
    """The credentials' secrets."""
    route: records.Route
    spare_route: records.Route
    policy: records.Policy
    rate_limits: dict[str, records.RateLimit]
    """One for each scope type."""
    budgets: dict[str, records.Budget]


def team_a(cast: Cast) -> dict[str, str]:
    return {"team_id": str(cast.team_a.id)}


def project(cast: Cast) -> dict[str, str]:
    return {"project_id": str(cast.project.id)}


def key(cast: Cast) -> dict[str, str]:
    return {"key_id": str(cast.key.id)}


def token(cast: Cast) -> dict[str, str]:
    return {"token_id": str(cast.token.id)}


def one(name: str, field: str) -> Callable[[Cast], dict[str, str]]:
    """The path parameter `name`, from the id of the catalogue's `field`."""
    return lambda cast: {name: str(getattr(cast.catalogue, field).id)}


DEPLOYMENT_SPEC = {
    "provider": "main",
    "upstreamModel": "small",
    "capabilities": ["chat"],
    "maxOutputTokens": 1000,
    "pricing": {"inputUsdPerMillion": 1, "outputUsdPerMillion": 2},
}


ROUTE_SPEC = {"targets": [{"deployment": "small"}]}
SCOPE_TYPES = ("org", "team", "project", "key", "route")
TEAM_OF: dict[str, Literal["a"] | None] = {
    "org": None,
    "team": "a",
    "project": "a",
    "key": "a",
    "route": None,
}
"""Who owns what applies to a scope of each type: team A, or nobody but org admins."""


def scope(cast: Cast, scope_type: str) -> dict[str, object]:
    names: dict[str, object] = {
        "org": True,
        "team": cast.team_a.name,
        "project": cast.project.name,
        "key": cast.key.prefix,
        "route": cast.catalogue.route.name,
    }
    return {scope_type: names[scope_type]}


def rate_limit(cast: Cast, scope_type: str) -> dict[str, object]:
    return {"scope": scope(cast, scope_type), "requestsPerMinute": 10}


def budget(cast: Cast, scope_type: str) -> dict[str, object]:
    return {"scope": scope(cast, scope_type), "period": "month", "limitUsd": "25"}


def policy(cast: Cast) -> dict[str, object]:
    return {"plugin": "pii", "bindings": [{"scope": scope(cast, "team")}]}


type Control = Literal["rate limit", "budget"]


def control_spec(cast: Cast, control: Control, scope_type: str) -> dict[str, object]:
    return rate_limit(cast, scope_type) if control == "rate limit" else budget(cast, scope_type)


def new_control(control: Control, scope_type: str) -> Callable[[Cast], dict[str, object]]:
    return lambda cast: {"name": "new", "spec": control_spec(cast, control, scope_type)}


def changed_control(control: Control, scope_type: str) -> Callable[[Cast], dict[str, object]]:
    return lambda cast: {"spec": control_spec(cast, control, scope_type)}


def control_id(control: Control, scope_type: str) -> Callable[[Cast], dict[str, str]]:
    def path(cast: Cast) -> dict[str, str]:
        if control == "rate limit":
            return {"rate_limit_id": str(cast.catalogue.rate_limits[scope_type].id)}
        return {"budget_id": str(cast.catalogue.budgets[scope_type].id)}

    return path


def new_secret(_: Cast) -> dict[str, object]:
    return {"secret": secrets.token_urlsafe(24)}


V1 = "/admin/v1"
CALLS: dict[tuple[str, str], Call | list[Call]] = {
    ("GET", f"{V1}/audit-events"): Call(team=None),
    ("GET", f"{V1}/org"): Call(team=None),
    ("PATCH", f"{V1}/org"): Call(team=None, body=lambda _: {"name": "Acme Two"}),
    ("GET", f"{V1}/users"): Call(team=None),
    ("POST", f"{V1}/users"): Call(
        team=None, body=lambda _: {"email": "new@acme.example", "name": "New"}
    ),
    ("GET", f"{V1}/users/{{user_id}}"): Call(
        team=None, path=lambda cast: {"user_id": str(cast.loner.id)}
    ),
    ("PATCH", f"{V1}/users/{{user_id}}"): Call(
        team=None, path=lambda cast: {"user_id": str(cast.loner.id)}, body=lambda _: {"name": "L"}
    ),
    ("GET", f"{V1}/teams"): Call(team=None, listing=True, listed=lambda cast: str(cast.team_a.id)),
    ("POST", f"{V1}/teams"): Call(team=None, body=lambda _: {"name": "new-team", "spec": {}}),
    ("GET", f"{V1}/teams/{{team_id}}"): Call(team="a", path=team_a),
    ("PUT", f"{V1}/teams/{{team_id}}"): Call(
        team="a", path=team_a, body=lambda _: {"spec": {"displayName": "Search"}}
    ),
    ("DELETE", f"{V1}/teams/{{team_id}}"): Call(
        team=None, path=lambda cast: {"team_id": str(cast.empty_team.id)}
    ),
    ("GET", f"{V1}/teams/{{team_id}}/members"): Call(team="a", path=team_a),
    ("PUT", f"{V1}/teams/{{team_id}}/members/{{user_id}}"): Call(
        team="a",
        path=lambda cast: team_a(cast) | {"user_id": str(cast.loner.id)},
        body=lambda _: {"role": "viewer"},
    ),
    ("DELETE", f"{V1}/teams/{{team_id}}/members/{{user_id}}"): Call(
        team="a", path=lambda cast: team_a(cast) | {"user_id": str(cast.viewer_of_a.id)}
    ),
    ("GET", f"{V1}/projects"): Call(
        team=None, listing=True, listed=lambda cast: str(cast.project.id)
    ),
    ("POST", f"{V1}/projects"): Call(
        team="a", body=lambda _: {"name": "new-app", "spec": {"team": "search"}}
    ),
    ("GET", f"{V1}/projects/{{project_id}}"): Call(team="a", path=project),
    ("PUT", f"{V1}/projects/{{project_id}}"): Call(
        team="a", path=project, body=lambda _: {"spec": {"team": "search", "displayName": "App"}}
    ),
    ("DELETE", f"{V1}/projects/{{project_id}}"): Call(
        team="a", path=lambda cast: {"project_id": str(cast.spare_project.id)}
    ),
    ("GET", f"{V1}/keys"): Call(team=None, listing=True, listed=lambda cast: str(cast.key.id)),
    ("POST", f"{V1}/keys"): Call(
        team="a", body=lambda cast: {"projectId": str(cast.project.id), "name": "ci"}
    ),
    ("GET", f"{V1}/keys/{{key_id}}"): Call(team="a", path=key),
    ("PATCH", f"{V1}/keys/{{key_id}}"): Call(team="a", path=key, body=lambda _: {"name": "x"}),
    ("POST", f"{V1}/keys/{{key_id}}/revoke"): Call(team="a", path=key),
    ("POST", f"{V1}/keys/{{key_id}}/rotate"): Call(team="a", path=key, body=lambda _: {}),
    ("GET", f"{V1}/admin-tokens"): Call(team=None),
    ("POST", f"{V1}/admin-tokens"): Call(
        team=None, body=lambda _: {"name": "deploy", "role": "viewer", "team": "search"}
    ),
    ("GET", f"{V1}/admin-tokens/{{token_id}}"): Call(team=None, path=token),
    ("POST", f"{V1}/admin-tokens/{{token_id}}/revoke"): Call(team=None, path=token),
    ("GET", f"{V1}/credentials"): Call(team=None),
    ("POST", f"{V1}/credentials"): Call(
        team=None, body=lambda cast: {"name": "new-credential"} | new_secret(cast)
    ),
    ("GET", f"{V1}/credentials/{{credential_id}}"): Call(
        team=None, path=one("credential_id", "credential")
    ),
    ("PATCH", f"{V1}/credentials/{{credential_id}}"): Call(
        team=None, path=one("credential_id", "credential"), body=new_secret
    ),
    ("DELETE", f"{V1}/credentials/{{credential_id}}"): Call(
        team=None, path=one("credential_id", "spare_credential")
    ),
    ("GET", f"{V1}/providers"): Call(team=None),
    ("POST", f"{V1}/providers"): Call(
        team=None,
        body=lambda _: {
            "name": "new-provider",
            "spec": {"type": "fake", "baseUrl": "http://fake.test", "credential": "main"},
        },
    ),
    ("GET", f"{V1}/providers/{{provider_id}}"): Call(
        team=None, path=one("provider_id", "provider")
    ),
    ("PUT", f"{V1}/providers/{{provider_id}}"): Call(
        team=None,
        path=one("provider_id", "provider"),
        body=lambda _: {"spec": {"type": "fake", "baseUrl": "http://other.test"}},
    ),
    ("DELETE", f"{V1}/providers/{{provider_id}}"): Call(
        team=None, path=one("provider_id", "spare_provider")
    ),
    ("GET", f"{V1}/deployments"): Call(team=None),
    ("POST", f"{V1}/deployments"): Call(
        team=None, body=lambda _: {"name": "new-model", "spec": DEPLOYMENT_SPEC}
    ),
    ("GET", f"{V1}/deployments/{{deployment_id}}"): Call(
        team=None, path=one("deployment_id", "deployment")
    ),
    ("PUT", f"{V1}/deployments/{{deployment_id}}"): Call(
        team=None,
        path=one("deployment_id", "deployment"),
        body=lambda _: {"spec": DEPLOYMENT_SPEC | {"upstreamModel": "large"}},
    ),
    ("DELETE", f"{V1}/deployments/{{deployment_id}}"): Call(
        team=None, path=one("deployment_id", "spare_deployment")
    ),
    ("GET", f"{V1}/routes"): Call(team=None),
    ("POST", f"{V1}/routes"): Call(team=None, body=lambda _: {"name": "new", "spec": ROUTE_SPEC}),
    ("GET", f"{V1}/routes/{{route_id}}"): Call(team=None, path=one("route_id", "route")),
    ("PUT", f"{V1}/routes/{{route_id}}"): Call(
        team=None,
        path=one("route_id", "route"),
        body=lambda _: {"spec": ROUTE_SPEC | {"strategy": "weighted"}},
    ),
    ("DELETE", f"{V1}/routes/{{route_id}}"): Call(team=None, path=one("route_id", "spare_route")),
    ("POST", f"{V1}/routes/{{alias}}/resolve"): Call(
        team=None, path=lambda cast: {"alias": cast.catalogue.route.name}
    ),
    ("GET", f"{V1}/policies"): Call(team=None),
    ("POST", f"{V1}/policies"): Call(team=None, body=lambda c: {"name": "new", "spec": policy(c)}),
    ("GET", f"{V1}/policies/{{policy_id}}"): Call(team=None, path=one("policy_id", "policy")),
    ("PUT", f"{V1}/policies/{{policy_id}}"): Call(
        team=None, path=one("policy_id", "policy"), body=lambda c: {"spec": policy(c)}
    ),
    ("DELETE", f"{V1}/policies/{{policy_id}}"): Call(team=None, path=one("policy_id", "policy")),
    ("GET", f"{V1}/rate-limits"): Call(
        team=None,
        listing=True,
        listed=lambda cast: str(cast.catalogue.rate_limits["team"].id),
    ),
    ("POST", f"{V1}/rate-limits"): [
        Call(team=TEAM_OF[t], body=new_control("rate limit", t)) for t in SCOPE_TYPES
    ],
    **{
        (method, f"{V1}/rate-limits/{{rate_limit_id}}"): [
            Call(
                team=TEAM_OF[t],
                path=control_id("rate limit", t),
                body=changed_control("rate limit", t) if method == "PUT" else None,
            )
            for t in SCOPE_TYPES
        ]
        for method in ("GET", "PUT", "DELETE")
    },
    ("GET", f"{V1}/budgets"): Call(
        team=None, listing=True, listed=lambda cast: str(cast.catalogue.budgets["team"].id)
    ),
    ("POST", f"{V1}/budgets"): [
        Call(team=TEAM_OF[t], body=new_control("budget", t)) for t in SCOPE_TYPES
    ],
    **{
        (method, f"{V1}/budgets/{{budget_id}}"): [
            Call(
                team=TEAM_OF[t],
                path=control_id("budget", t),
                body=changed_control("budget", t) if method == "PUT" else None,
            )
            for t in SCOPE_TYPES
        ]
        for method in ("GET", "PUT", "DELETE")
    },
}
"""One entry for every endpoint that has an `Allow` rule."""


@dataclass(frozen=True)
class Endpoint:
    method: str
    path: str
    rule: Allow | Anyone | Myself


def rule_of(label: str, dependant: Dependant) -> Allow | Anyone | Myself:
    found = []
    pending = [dependant]
    while pending:
        current = pending.pop()
        if isinstance(current.call, (Allow, Anyone, Myself)):
            found.append(current.call)
        pending.extend(current.dependencies)
    assert len(found) == 1, f"{label} has rules {found}"
    return found[0]


def endpoints(app: FastAPI) -> list[Endpoint]:
    """Every endpoint of the API, with its full path."""
    found = []
    for context in iter_route_contexts(app.routes):
        if not isinstance(context.route, APIRoute):
            continue
        assert context.path is not None
        for method in sorted(context.methods or ()):
            label = f"{method} {context.path}"
            found.append(Endpoint(method, context.path, rule_of(label, context.route.dependant)))
    return found


async def test_every_endpoint_has_one_rule(app: FastAPI) -> None:
    assert len(endpoints(app)) >= 4


async def test_every_endpoint_with_a_rule_is_in_the_matrix(app: FastAPI) -> None:
    ruled = {(e.method, e.path) for e in endpoints(app) if isinstance(e.rule, Allow)}
    assert ruled == set(CALLS)


def expected(who: Who, rule: Allow, call: Call) -> int | None:
    """The status the caller should get: `None` for success, else 401, 403 or 404."""
    team = call.team
    if not who.headers:
        return 401
    if call.listing:
        return None
    if who.org_admin or (rule.action == "read" and rule.kind in CATALOGUE):
        return None
    if team is None or rule.kind not in TEAM_KINDS:
        return 403
    if who.where != "own team" or who.role is None:
        return 404
    return None if (rule.action, rule.kind) in ROLES[who.role] else 403


async def sign_in(client: httpx2.AsyncClient, email: str, password: str) -> dict[str, str]:
    answer = await client.post("/admin/v1/auth/login", json={"email": email, "password": password})
    assert answer.status_code == 200, answer.text
    cookie = answer.headers["set-cookie"].split(";")[0]
    client.cookies.clear()
    return {"cookie": cookie, CSRF_HEADER: answer.json()["csrfToken"]}


@pytest.fixture
async def cast(client: httpx2.AsyncClient, world: World, seed: Seed) -> Cast:
    org = world.org.id
    scope = seed.scope(org)
    team_a = world.team
    team_b = await scope.teams.add(records.Team(id=seed.services.ids.new(), name="billing"))
    callers = [
        Who("nobody signed in", {}),
        Who("org admin", await sign_in(client, world.admin.email, world.password), org_admin=True),
    ]
    issued, _ = await seed.token(org)
    callers.append(Who("org admin token", {"authorization": f"Bearer {issued.text}"}, True))

    passwords = [world.password]
    loner_password = secrets.token_urlsafe(16)
    passwords.append(loner_password)
    loner = await seed.user(org, "loner@acme.example", password=loner_password)
    ids = seed.services.ids
    empty_team = await scope.teams.add(records.Team(id=ids.new(), name="empty"))
    app_project = await scope.projects.add(
        records.Project(id=ids.new(), team_id=team_a.id, name="app")
    )
    spare = await scope.projects.add(records.Project(id=ids.new(), team_id=team_a.id, name="spare"))
    _, target_token = await seed.token(org, role="viewer", team_id=team_a.id)
    issued_key = tokens.issue("gateway key")
    app_key = await scope.api_keys.add(
        records.ApiKey(
            id=ids.new(),
            project_id=app_project.id,
            name="app",
            prefix=issued_key.prefix,
            secret_hmac=seed.services.pepper.digest("gateway key", issued_key.secret),
        )
    )
    catalogue = await add_catalogue(
        seed, org, {"team": team_a.id, "project": app_project.id, "key": app_key.id}
    )
    viewer_of_a = None
    callers.append(
        Who("user in no team", await sign_in(client, "loner@acme.example", loner_password))
    )

    for role in ROLES:
        places: tuple[tuple[records.Team, Where], ...] = (
            (team_a, "own team"),
            (team_b, "other team"),
        )
        for team, where in places:
            password = secrets.token_urlsafe(16)
            passwords.append(password)
            email = f"{role}-{team.name}@acme.example"
            user = await seed.user(org, email, password=password)
            if (role, where) == ("viewer", "own team"):
                viewer_of_a = user
            await scope.memberships.add(
                records.Membership(team_id=team.id, user_id=user.id, role=role)
            )
            headers = await sign_in(client, email, password)
            callers.append(Who(f"{role} of {where}", headers, role=role, where=where))
            issued, _ = await seed.token(org, role=role, team_id=team.id)
            bearer = {"authorization": f"Bearer {issued.text}"}
            callers.append(Who(f"{role} token of {where}", bearer, role=role, where=where))
    assert viewer_of_a is not None
    plain = [*passwords, issued_key.secret, issued_key.text, *catalogue.secrets]
    for who in callers:
        plain += [secret_of(name, value) for name, value in who.headers.items()]
    material = plain + await stored_secrets(seed.connection, org)
    return Cast(
        world=world,
        team_a=team_a,
        team_b=team_b,
        empty_team=empty_team,
        project=app_project,
        spare_project=spare,
        loner=loner,
        viewer_of_a=viewer_of_a,
        key=app_key,
        token=target_token,
        catalogue=catalogue,
        callers=callers,
        material=material,
    )


def secret_of(header: str, value: str) -> str:
    """The secret part of a header that a caller sends."""
    if header == "authorization":
        return value.removeprefix("Bearer ")
    if header == "cookie":
        return value.partition("=")[2].partition(".")[2]
    return value


async def stored_secrets(connection: AsyncConnection, org: UUID) -> list[str]:
    """HMACs, password hashes and ciphertexts, in every encoding an answer could use."""
    columns = [
        schema.api_keys.c.secret_hmac,
        schema.admin_tokens.c.secret_hmac,
        schema.sessions.c.secret_hmac,
        schema.sessions.c.csrf_hmac,
        schema.users.c.password_hash,
        schema.credentials.c.ciphertext,
        schema.credentials.c.wrapped_dek,
    ]
    found: list[str] = []
    for column in columns:
        statement = select(column).where(column.table.c.org_id == org)
        rows = await connection.execute(statement, execution_options={ORG_OPTION: org})
        for value in rows.scalars():
            if isinstance(value, bytes):
                found += encodings(value)
            elif isinstance(value, str):
                found.append(value)
    assert found
    return found


async def add_catalogue(seed: Seed, org: UUID, owned: dict[str, UUID]) -> Catalogue:
    """`owned` holds the ids of team A, its project and its key."""
    scope, ids, keyring = seed.scope(org), seed.services.ids, seed.services.keyring
    credentials, plaintexts = [], []
    for name in ("main", "spare"):
        credential_id = ids.new()
        plaintexts.append(secrets.token_urlsafe(24))
        sealed = crypto.seal(
            SecretStr(plaintexts[-1]),
            org_id=org,
            credential_id=credential_id,
            keyring=keyring,
        )
        credentials.append(
            await scope.credentials.add(
                records.Credential(
                    id=credential_id,
                    name=name,
                    ciphertext=sealed.ciphertext,
                    wrapped_dek=sealed.wrapped_dek,
                    kek_id=sealed.kek_id,
                )
            )
        )
    providers = [
        await scope.providers.add(
            records.Provider(id=ids.new(), name=name, type="fake", credential_id=credential)
        )
        for name, credential in (("main", credentials[0].id), ("spare", None))
    ]
    deployments = [
        await scope.deployments.add(
            records.Deployment(
                id=ids.new(),
                name=name,
                provider_id=providers[0].id,
                upstream_model=name,
                capabilities=["chat"],
                max_output_tokens=1000,
                price_input_per_mtok=1,
                price_output_per_mtok=2,
            )
        )
        for name in ("small", "spare")
    ]
    routes = []
    for name in ("main", "spare"):
        route = await scope.routes.add(records.Route(id=ids.new(), name=name))
        await scope.route_targets.replace(
            route.id,
            [records.RouteTarget(route_id=route.id, deployment_id=deployments[0].id, position=0)],
        )
        routes.append(route)
    policy = await scope.policies.add(records.Policy(id=ids.new(), name="pii", plugin="pii"))
    await scope.policy_bindings.replace(
        policy.id,
        [records.PolicyBinding(policy_id=policy.id, scope_type="team", scope_id=owned["team"])],
    )
    scope_ids = owned | {"org": org, "route": routes[0].id}
    rate_limits = {
        scope_type: await scope.rate_limits.add(
            records.RateLimit(
                id=ids.new(),
                name=f"on-{scope_type}",
                scope_type=scope_type,
                scope_id=scope_ids[scope_type],
                requests_per_minute=60,
            )
        )
        for scope_type in SCOPE_TYPES
    }
    budgets = {
        scope_type: await scope.budgets.add(
            records.Budget(
                id=ids.new(),
                name=f"on-{scope_type}",
                scope_type=scope_type,
                scope_id=scope_ids[scope_type],
                period="month",
                limit_micros=100_000_000,
            )
        )
        for scope_type in SCOPE_TYPES
    }
    return Catalogue(
        secrets=plaintexts,
        route=routes[0],
        spare_route=routes[1],
        policy=policy,
        rate_limits=rate_limits,
        budgets=budgets,
        credential=credentials[0],
        spare_credential=credentials[1],
        provider=providers[0],
        spare_provider=providers[1],
        deployment=deployments[0],
        spare_deployment=deployments[1],
    )


async def audit_count(connection: AsyncConnection, org: UUID) -> int:
    statement = (
        select(func.count())
        .select_from(schema.audit_events)
        .where(schema.audit_events.c.org_id == org)
    )
    result = await connection.execute(statement, execution_options={ORG_OPTION: org})
    return int(result.scalar_one())


async def test_the_matrix(
    app: FastAPI, client: httpx2.AsyncClient, cast: Cast, connection: AsyncConnection
) -> None:
    await run_the_matrix(app, client, cast, connection, from_files=False)


async def test_the_matrix_in_file_mode(
    services: Services, cast: Cast, connection: AsyncConnection, tmp_path: Path
) -> None:
    """What the config files hold is read, and changed nowhere; the rest works as before."""
    app = create_app(replace(services, settings=settings(config_dir=tmp_path)))
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url=BASE_URL
    ) as client:
        await run_the_matrix(app, client, cast, connection, from_files=True)


async def run_the_matrix(
    app: FastAPI,
    client: httpx2.AsyncClient,
    cast: Cast,
    connection: AsyncConnection,
    *,
    from_files: bool,
) -> None:
    cells = 0
    for endpoint in endpoints(app):
        rule, method = endpoint.rule, endpoint.method
        if not isinstance(rule, Allow):
            continue
        listed = CALLS[method, endpoint.path]
        for call, who in [
            (call, who)
            for call in (listed if isinstance(listed, list) else [listed])
            for who in cast.callers
        ]:
            path = endpoint.path.format(**(call.path(cast) if call.path else {}))
            async with connection.begin_nested() as cell:
                before = await audit_count(connection, cast.world.org.id)
                answer = await client.request(
                    method,
                    path,
                    headers=who.headers,
                    json=call.body(cast) if call.body else None,
                )
                status = expected(who, rule, call)
                if from_files and status is None and rule.action == "write":
                    status = CONFLICT if rule.kind in FILE_KINDS else None
                label = f"{method} {endpoint.path} as {who.label}: {answer.text}"
                leaked = [secret for secret in cast.material if secret in answer.text]
                assert not leaked, label
                if status is None:
                    assert answer.status_code < 400, label
                    if call.listed is not None:
                        shown = call.listed(cast) in [item["id"] for item in answer.json()["items"]]
                        may_read = expected(who, rule, replace(call, team="a", listing=False))
                        assert shown == (may_read is None), label
                    events = await audit_count(connection, cast.world.org.id) - before
                    assert events == (1 if rule.action == "write" else 0), label
                else:
                    assert answer.status_code == status, label
                    if status == CONFLICT:
                        assert answer.json()["error"]["type"] == "managed_by_files", label
                await cell.rollback()
            cells += 1
    variants = sum(len(c) if isinstance(c, list) else 1 for c in CALLS.values())
    assert cells == variants * len(cast.callers)


async def test_signing_in_needs_nobody_and_me_needs_somebody(
    client: httpx2.AsyncClient, cast: Cast
) -> None:
    for who in cast.callers:
        answer = await client.get("/admin/v1/auth/me", headers=who.headers)
        assert answer.status_code == (200 if who.headers else 401), who.label


async def test_the_session_endpoints_leak_nothing(
    client: httpx2.AsyncClient, cast: Cast, connection: AsyncConnection
) -> None:
    """Sign-in, sign-out, `/me` and the password change have no rule, so the matrix skips them."""
    sign_in_body = {"email": cast.world.admin.email, "password": cast.world.password}
    for who in cast.callers:
        # `/me` gives a session its own CSRF token back, by design.
        own = {secret_of(name, value) for name, value in who.headers.items() if name == CSRF_HEADER}
        calls = [
            ("GET", "/admin/v1/auth/me", None),
            ("POST", "/admin/v1/auth/logout", None),
            ("POST", "/admin/v1/auth/password", {"currentPassword": "no", "newPassword": "x" * 12}),
            ("POST", "/admin/v1/auth/login", sign_in_body),
        ]
        for method, path, body in calls:
            async with connection.begin_nested() as cell:
                answer = await client.request(method, path, headers=who.headers, json=body)
                client.cookies.clear()
                text = answer.text + "".join(answer.headers.get_list("set-cookie"))
                leaked = [s for s in cast.material if s in text and s not in own]
                assert not leaked, f"{method} {path} as {who.label}: {answer.text}"
                await cell.rollback()


async def test_by_hand(client: httpx2.AsyncClient, cast: Cast) -> None:
    """A few cells written out, without `expected`."""
    by_label = {who.label: who.headers for who in cast.callers}
    url = "/admin/v1/audit-events"
    assert (await client.get(url, headers=by_label["org admin"])).status_code == 200
    assert (await client.get(url, headers=by_label["org admin token"])).status_code == 200
    assert (await client.get(url, headers=by_label["admin of own team"])).status_code == 403
    assert (await client.get(url, headers=by_label["viewer token of own team"])).status_code == 403
    assert (await client.get(url, headers={})).status_code == 401


@pytest.mark.parametrize("mistake", ["no team check", "no audit event", "two audit events"])
async def test_a_handler_that_skips_a_step_fails(
    app: FastAPI, client: httpx2.AsyncClient, cast: Cast, mistake: str
) -> None:
    kind: Kind = "teams"
    action: Action = "read" if mistake == "no team check" else "write"

    # A default, not `Annotated`: the annotation is read as text, without this function's names.
    async def handler(access: Access = allow(action, kind)) -> dict[str, str]:  # type: ignore[assignment]  # noqa: B008
        if mistake != "no team check":
            access.check(cast.team_a.id)
        for _ in range(2 if mistake == "two audit events" else 0):
            await access.record("update team", ("team", cast.team_a.id))
        return {}

    app.add_api_route("/admin/v1/broken", handler, methods=["POST"])
    admin = next(who for who in cast.callers if who.label == "org admin")
    with pytest.raises(RuntimeError, match=r"never checked|audit events"):
        await client.post("/admin/v1/broken", headers=admin.headers)
