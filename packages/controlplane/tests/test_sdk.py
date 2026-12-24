"""The generated client against the real admin API: every resource, there and back."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING

import httpx2
import pytest
from sqlalchemy import select

from tallygate.config import crypto
from tallygate.core.money import Money
from tallygate.sdk import AdminApiError, AdminClient
from tallygate.sdk.models import (
    Binding,
    BudgetChange,
    BudgetSpec,
    CredentialChange,
    DeploymentChange,
    DeploymentSpec,
    KeyChange,
    MemberRole,
    NewAdminToken,
    NewBudget,
    NewCredential,
    NewDeployment,
    NewKey,
    NewPolicy,
    NewProject,
    NewProvider,
    NewRateLimit,
    NewRoute,
    NewTeam,
    NewUser,
    OrganizationChange,
    PolicyChange,
    PolicySpec,
    PricingSpec,
    ProjectChange,
    ProjectSpec,
    ProviderChange,
    ProviderSpec,
    RateLimitChange,
    RateLimitSpec,
    Rotation,
    RouteChange,
    RouteSpec,
    Scope,
    Target,
    TeamChange,
    TeamSpec,
    UserChange,
)
from tallygate.store import schema
from tallygate.store.guard import ORG_OPTION

from .conftest import BASE_URL

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncConnection

    from tallygate.controlplane.context import Services

    from .conftest import Seed, World

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


@pytest.fixture
async def admin(app: FastAPI, world: World, seed: Seed) -> AsyncIterator[AdminClient]:
    issued, _ = await seed.token(world.org.id)
    async with AdminClient(
        BASE_URL, issued.text, transport=httpx2.ASGITransport(app=app)
    ) as client:
        yield client


async def test_people_and_teams(admin: AdminClient, world: World) -> None:
    me = await admin.me()
    assert me.org_admin
    org = await admin.get_organization()
    renamed = await admin.update_organization(
        OrganizationChange(name="Acme Inc"), if_match=org.version
    )
    assert renamed.name == "Acme Inc"

    team = await admin.create_team(
        NewTeam(name="ads", spec=TeamSpec(display_name="Search", labels={"cost": "r-and-d"}))
    )
    assert (await admin.get_team(team.id)) == team
    same = await admin.update_team(team.id, TeamChange(spec=team.spec), if_match=team.version)
    assert (same.spec, same.version) == (team.spec, team.version + 1)
    with pytest.raises(AdminApiError) as stale:
        await admin.update_team(team.id, TeamChange(spec=team.spec), if_match=team.version)
    assert stale.value.status == 412

    user = await admin.create_user(
        NewUser(email="bo@acme.example", name="Bo", password=secrets.token_urlsafe(16))
    )
    await admin.update_user(user.id, UserChange(name="Bo B"))
    await admin.set_member(team.id, user.id, MemberRole(role="viewer"))
    members = await admin.list_members(team.id)
    assert [(m.user_id, m.role) for m in members.items] == [(user.id, "viewer")]
    assert {u.email async for u in admin.every(admin.list_users)} == {
        world.admin.email,
        "bo@acme.example",
    }

    project = await admin.create_project(
        NewProject(name="app", spec=ProjectSpec(team="ads", display_name="App"))
    )
    moved = await admin.update_project(project.id, ProjectChange(spec=project.spec))
    assert moved.spec == project.spec
    in_team = [p.id async for p in admin.every(partial(admin.list_projects, team_id=team.id))]
    assert in_team == [project.id]

    token = await admin.create_admin_token(NewAdminToken(name="ci", role="viewer", team="ads"))
    assert token.secret.startswith("tg-admin-")
    await admin.revoke_admin_token(token.token.id)
    assert (await admin.get_admin_token(token.token.id)).revoked_at is not None


async def test_keys(admin: AdminClient) -> None:
    await admin.create_team(NewTeam(name="ads", spec=TeamSpec()))
    project = await admin.create_project(NewProject(name="app", spec=ProjectSpec(team="ads")))
    expires = datetime.now(UTC) + timedelta(days=30)
    issued = await admin.create_key(
        NewKey(project_id=project.id, name="app", scopes=["chat"], expires_at=expires)
    )
    assert issued.secret.startswith(f"tg-live-{issued.key.prefix}_")
    key = await admin.get_key(issued.key.id)
    assert (key.scopes, key.expires_at) == (["chat"], expires)
    changed = await admin.update_key(key.id, KeyChange(ip_allowlist=["10.0.0.0/8"]))
    assert (changed.ip_allowlist, changed.scopes) == (["10.0.0.0/8"], ["chat"])
    successor = await admin.rotate_key(key.id, Rotation(grace_hours=0))
    assert successor.key.rotated_from_id == key.id
    await admin.revoke_key(successor.key.id)
    listed = [k.id async for k in admin.every(partial(admin.list_keys, project_id=project.id))]
    assert sorted(listed) == sorted([key.id, successor.key.id])


async def test_models_routes_and_limits(
    admin: AdminClient, world: World, services: Services, connection: AsyncConnection
) -> None:
    secret = secrets.token_urlsafe(24)
    credential = await admin.create_credential(NewCredential(name="openai", secret=secret))
    rotated = secrets.token_urlsafe(24)
    await admin.update_credential(credential.id, CredentialChange(secret=rotated))
    stored = (
        (
            await connection.execute(
                select(schema.credentials).where(
                    schema.credentials.c.org_id == world.org.id,
                    schema.credentials.c.id == credential.id,
                ),
                execution_options={ORG_OPTION: world.org.id},
            )
        )
        .mappings()
        .one()
    )
    sealed = crypto.Sealed(stored["ciphertext"], stored["wrapped_dek"], stored["kek_id"])
    opened = crypto.unseal(
        sealed, org_id=world.org.id, credential_id=credential.id, keyring=services.keyring
    )
    # What was sent is what was stored: not the `**********` that a SecretStr would send.
    assert opened.get_secret_value() == rotated

    provider = await admin.create_provider(
        NewProvider(
            name="openai",
            spec=ProviderSpec(
                type="openai", base_url="https://api.openai.com/v1", credential="openai"
            ),
        )
    )
    assert (await admin.update_provider(provider.id, ProviderChange(spec=provider.spec))).spec == (
        provider.spec
    )
    pricing = PricingSpec(
        input_usd_per_million=Money.from_usd(2),
        output_usd_per_million=Money.from_usd(Decimal("0.15")),
    )
    deployment = await admin.create_deployment(
        NewDeployment(
            name="small",
            spec=DeploymentSpec(
                provider="openai",
                upstream_model="gpt-small",
                capabilities=["chat"],
                max_output_tokens=1000,
                pricing=pricing,
            ),
        )
    )
    assert deployment.spec.pricing.output_usd_per_million == Money(150_000)
    assert deployment.spec.pricing.request_usd == Money(0)
    again = await admin.update_deployment(deployment.id, DeploymentChange(spec=deployment.spec))
    assert again.spec == deployment.spec

    route = await admin.create_route(
        NewRoute(name="chat", spec=RouteSpec(targets=[Target(deployment="small", weight=2)]))
    )
    assert (await admin.update_route(route.id, RouteChange(spec=route.spec))).spec == route.spec
    policy = await admin.create_policy(
        NewPolicy(
            name="pii",
            spec=PolicySpec(
                plugin="pii",
                config={"action": "redact", "kinds": ["email"]},
                bindings=[Binding(scope=Scope(org=True))],
            ),
        )
    )
    assert (await admin.update_policy(policy.id, PolicyChange(spec=policy.spec))).spec == (
        policy.spec
    )

    await admin.create_team(NewTeam(name="ads", spec=TeamSpec()))
    limit = await admin.create_rate_limit(
        NewRateLimit(
            name="ads",
            spec=RateLimitSpec(scope=Scope(team="ads"), route="chat", requests_per_minute=60),
        )
    )
    assert limit.spec.scope == Scope(team="ads")
    same = await admin.update_rate_limit(limit.id, RateLimitChange(spec=limit.spec))
    assert same.spec == limit.spec
    budget = await admin.create_budget(
        NewBudget(
            name="ads",
            spec=BudgetSpec(scope=Scope(team="ads"), period="month", limit_usd=Money.from_usd(250)),
        )
    )
    assert budget.spec.limit_usd == Money(250_000_000)
    assert (await admin.update_budget(budget.id, BudgetChange(spec=budget.spec))).spec == (
        budget.spec
    )
    assert [b.id async for b in admin.every(admin.list_budgets)] == [budget.id]

    with pytest.raises(AdminApiError) as in_use:
        await admin.delete_route(route.id)
    assert (in_use.value.status, in_use.value.type) == (409, "conflict")
    for delete in (
        partial(admin.delete_rate_limit, limit.id),
        partial(admin.delete_budget, budget.id),
        partial(admin.delete_policy, policy.id),
        partial(admin.delete_route, route.id),
        partial(admin.delete_deployment, deployment.id),
        partial(admin.delete_provider, provider.id),
        partial(admin.delete_credential, credential.id),
    ):
        await delete()
    events = [event.action async for event in admin.every(admin.list_audit_events)]
    assert "delete credential" in events
