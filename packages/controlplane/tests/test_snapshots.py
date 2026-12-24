"""Compiling the store into a snapshot (ADR 0021)."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import httpx2
import pytest
from pydantic import ValidationError

from tallygate.config import tokens
from tallygate.config.snapshot import Snapshot, SnapshotConfig
from tallygate.controlplane.snapshots import compile_config
from tallygate.core.money import Money
from tallygate.sdk import AdminClient
from tallygate.sdk.models import (
    Binding,
    BudgetSpec,
    DeploymentSpec,
    KeyChange,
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
    PolicySpec,
    PricingSpec,
    ProjectSpec,
    ProviderChange,
    ProviderSpec,
    RateLimitSpec,
    Rotation,
    RouteSpec,
    Scope,
    Target,
    TeamSpec,
)
from tallygate.store.repositories import OrgScope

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


async def compiled(connection: AsyncConnection, world: World) -> SnapshotConfig:
    return await compile_config(OrgScope(connection, world.org.id))


async def test_everything_the_gateway_needs(
    admin: AdminClient, world: World, services: Services, connection: AsyncConnection
) -> None:
    secret = secrets.token_urlsafe(24)
    await admin.create_credential(NewCredential(name="openai", secret=secret))
    provider = await admin.create_provider(
        NewProvider(name="openai", spec=ProviderSpec(type="openai", credential="openai"))
    )
    pricing = PricingSpec(
        input_usd_per_million=Money.from_usd(2), output_usd_per_million=Money.from_usd(8)
    )
    await admin.create_deployment(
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
    await admin.create_route(
        NewRoute(name="chat", spec=RouteSpec(targets=[Target(deployment="small")]))
    )
    await admin.create_team(NewTeam(name="ads", spec=TeamSpec()))
    project = await admin.create_project(NewProject(name="app", spec=ProjectSpec(team="ads")))
    expires = datetime.now(UTC) + timedelta(days=30)
    first = await admin.create_key(
        NewKey(project_id=project.id, name="app", scopes=["chat"], expires_at=expires)
    )
    await admin.update_key(first.key.id, KeyChange(ip_allowlist=["10.0.0.0/8"]))
    second = await admin.rotate_key(first.key.id, Rotation(grace_hours=1))
    third = await admin.rotate_key(second.key.id, Rotation(grace_hours=1))
    gone = await admin.create_key(NewKey(project_id=project.id, name="gone"))
    await admin.revoke_key(gone.key.id)
    await admin.create_policy(
        NewPolicy(
            name="pii",
            spec=PolicySpec(
                plugin="pii",
                config={"action": "redact"},
                bindings=[Binding(scope=Scope(team="ads"))],
            ),
        )
    )
    await admin.create_rate_limit(
        NewRateLimit(
            name="app",
            spec=RateLimitSpec(scope=Scope(key=first.key.prefix), requests_per_minute=60),
        )
    )
    await admin.create_budget(
        NewBudget(
            name="ads",
            spec=BudgetSpec(scope=Scope(team="ads"), period="month", limit_usd=Money.from_usd(250)),
        )
    )

    config = await compiled(connection, world)
    assert config.org == world.org.id
    # Revoked keys are left out. The others say where they come from.
    keys = {key.prefix: key for key in config.keys}
    assert set(keys) == {first.key.prefix, second.key.prefix, third.key.prefix}
    newest = keys[third.key.prefix]
    assert newest.lineage == (third.key.prefix, second.key.prefix, first.key.prefix)
    assert (newest.team, newest.project, newest.scopes) == ("ads", "app", ("chat",))
    assert [str(network) for network in newest.ip_allowlist] == ["10.0.0.0/8"]
    found = tokens.parse("gateway key", third.secret)
    assert found is not None
    assert newest.secret_hmac == services.pepper.digest("gateway key", found[1]).hex()

    [credential] = config.credentials
    assert credential.name == "openai"
    assert secret not in config.canonical().decode()
    assert [p.name for p in config.providers] == ["openai"]
    assert config.deployments[0].spec.pricing.output_usd_per_million == Money.from_usd(8)
    assert config.routes[0].spec.targets[0].deployment == "small"
    assert config.policies[0].spec.bindings[0].scope.team == "ads"
    assert config.rate_limits[0].spec.scope.key == first.key.prefix
    assert config.budgets[0].spec.limit_usd == Money.from_usd(250)

    # A change that changes nothing keeps the bytes, and a real one does not.
    before = config.canonical()
    await admin.update_provider(provider.id, ProviderChange(spec=provider.spec))
    assert (await compiled(connection, world)).canonical() == before
    moved = provider.spec.model_copy(update={"base_url": "https://llm.example.com/v1"})
    await admin.update_provider(provider.id, ProviderChange(spec=moved))
    assert (await compiled(connection, world)).sha256() != config.sha256()


async def test_an_empty_organisation(connection: AsyncConnection, world: World) -> None:
    config = await compiled(connection, world)
    assert (config.keys, config.routes) == ((), ())


async def test_a_snapshot_reads_back_the_same(connection: AsyncConnection, world: World) -> None:
    config = await compiled(connection, world)
    snapshot = Snapshot.of(config, 3)
    data = snapshot.canonical()
    assert Snapshot.model_validate_json(data) == snapshot
    assert Snapshot.model_validate_json(data).canonical() == data
    wrong = data.replace(snapshot.sha256.encode(), b"0" * 64)
    with pytest.raises(ValidationError, match="hash does not match"):
        Snapshot.model_validate_json(wrong)
