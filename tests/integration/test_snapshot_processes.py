"""The control plane and gateways as real processes, with Postgres and Redis (ADR 0021).

- A revoked key stops working on every gateway within two seconds, with Redis.
- Without Redis, it stops working when each gateway next polls.
- A gateway keeps serving while the control plane and Postgres are down, and a gateway
  restarted during that outage is ready from its kept snapshot.
- In file mode, the files reach gateways, and a broken file stops neither the control plane
  nor the revoking of a key (ADR 0022).
"""

from __future__ import annotations

import dataclasses
import re
import secrets
import time
from contextlib import ExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING

import anyio
import httpx2
import pytest

from tallygate.config import crypto, tokens
from tallygate.config.signing import generate_internal_secret
from tallygate.core.money import Money
from tallygate.sdk import AdminApiError, AdminClient
from tallygate.sdk.models import (
    DeploymentSpec,
    NewAdminToken,
    NewCredential,
    NewDeployment,
    NewKey,
    NewProject,
    NewProvider,
    NewRoute,
    NewTeam,
    PricingSpec,
    ProjectSpec,
    ProviderSpec,
    RouteSpec,
    Target,
    TeamSpec,
)
from tallygate.testing.postgres import postgres_server
from tallygate.testing.processes import free_port, run_tallygate, tallygate

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator, Mapping
    from pathlib import Path
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = [pytest.mark.integration, pytest.mark.anyio]

HELLO = {"model": "chat", "messages": [{"role": "user", "content": "Say hello."}]}


@dataclass
class Stack:
    """The secrets and addresses that the processes share."""

    secrets: dict[str, str]
    database_url: str
    provider: str
    admin_port: int
    internal_port: int
    redis_url: str

    @property
    def admin(self) -> str:
        return f"http://127.0.0.1:{self.admin_port}"

    def controlplane(
        self, *, redis: bool = True, extra: Mapping[str, str] | None = None
    ) -> ExitStack:
        stack = ExitStack()
        settings = dict(extra or {}) | {
            "TALLYGATE_CONTROLPLANE_DATABASE_URL": self.database_url,
            "TALLYGATE_CONTROLPLANE_PORT": str(self.admin_port),
            "TALLYGATE_CONTROLPLANE_INTERNAL_PORT": str(self.internal_port),
            "TALLYGATE_CONTROLPLANE_ALLOW_PRIVATE_UPSTREAMS": "true",
        }
        if redis:
            settings["TALLYGATE_CONTROLPLANE_REDIS_URL"] = self.redis_url
        stack.enter_context(
            tallygate(
                "controlplane",
                ready=f"http://127.0.0.1:{self.internal_port}/healthz",
                **self.secrets,
                **settings,
            )
        )
        return stack

    def gateway(
        self, port: int, kept: Path, *, redis: bool = True, poll_seconds: int = 300
    ) -> ExitStack:
        stack = ExitStack()
        settings = {
            "TALLYGATE_DATAPLANE_CONTROL_PLANE_URL": f"http://127.0.0.1:{self.internal_port}",
            "TALLYGATE_DATAPLANE_SNAPSHOT_FILE": str(kept),
            "TALLYGATE_DATAPLANE_POLL_SECONDS": str(poll_seconds),
            "TALLYGATE_DATAPLANE_PORT": str(port),
            "TALLYGATE_DATAPLANE_ALLOW_PRIVATE_UPSTREAMS": "true",
        }
        if redis:
            settings["TALLYGATE_DATAPLANE_REDIS_URL"] = self.redis_url
        stack.enter_context(
            tallygate(
                "dataplane", ready=f"http://127.0.0.1:{port}/readyz", **self.secrets, **settings
            )
        )
        return stack


@pytest.fixture
def provider() -> Iterator[str]:
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    with tallygate("fake-provider", "--port", str(port), ready=f"{url}/v1/models"):
        yield url


@pytest.fixture
def stack(engine: AsyncEngine, redis_url: str, provider: str) -> Stack:
    shared = {
        "TALLYGATE_PEPPER": tokens.generate_pepper(),
        "TALLYGATE_KEK": crypto.generate_key(),
        "TALLYGATE_INTERNAL_SECRET": generate_internal_secret(),
    }
    database_url = engine.url.render_as_string(hide_password=False)
    return Stack(shared, database_url, provider, free_port(), free_port(), redis_url)


async def admin_client(stack: Stack) -> AdminClient:
    """Bootstrap, sign in, and make an admin token."""
    printed = run_tallygate(
        "bootstrap",
        "root@example.com",
        TALLYGATE_CONTROLPLANE_DATABASE_URL=stack.database_url,
        **stack.secrets,
    )
    found = re.search(r"Password, shown only now: (\S+)", printed)
    assert found is not None
    async with httpx2.AsyncClient(base_url=stack.admin, trust_env=False) as client:
        answer = await client.post(
            "/admin/v1/auth/login",
            json={"email": "root@example.com", "password": found[1]},
        )
        assert answer.status_code == 200, answer.text
        headers = {
            "cookie": answer.headers["set-cookie"].split(";")[0],
            "x-tallygate-csrf": answer.json()["csrfToken"],
        }
        client.cookies.clear()
        body = NewAdminToken(name="test", role="org_admin").model_dump(mode="json", by_alias=True)
        made = await client.post("/admin/v1/admin-tokens", json=body, headers=headers)
        assert made.status_code == 201, made.text
    return AdminClient(stack.admin, made.json()["secret"])


async def a_key(admin: AdminClient, stack: Stack) -> tuple[UUID, str]:
    """A route to the fake provider, and a key for it. Its id and its text."""
    await admin.create_credential(NewCredential(name="fake", secret=secrets.token_urlsafe(16)))
    await admin.create_provider(
        NewProvider(
            name="fake",
            spec=ProviderSpec(type="fake", base_url=f"{stack.provider}/v1", credential="fake"),
        )
    )
    free = PricingSpec(
        input_usd_per_million=Money.from_usd(0), output_usd_per_million=Money.from_usd(0)
    )
    await admin.create_deployment(
        NewDeployment(
            name="hello",
            spec=DeploymentSpec(
                provider="fake",
                upstream_model="fake/tokens=3",
                capabilities=["chat"],
                max_output_tokens=100,
                pricing=free,
            ),
        )
    )
    await admin.create_route(
        NewRoute(name="chat", spec=RouteSpec(targets=[Target(deployment="hello")]))
    )
    await admin.create_team(NewTeam(name="ads", spec=TeamSpec()))
    project = await admin.create_project(NewProject(name="app", spec=ProjectSpec(team="ads")))
    issued = await admin.create_key(NewKey(project_id=project.id, name="app"))
    return issued.key.id, issued.secret


def chat(port: int, key: str, route: str = "chat") -> int:
    answer = httpx2.post(
        f"http://127.0.0.1:{port}/v1/chat/completions",
        json=HELLO | {"model": route},
        headers={"authorization": f"Bearer {key}"},
        trust_env=False,
        timeout=10,
    )
    return answer.status_code


async def within(seconds: float, condition: Callable[[], bool]) -> float:
    """How long the condition took to become true, failing after `seconds`."""
    start = time.monotonic()
    with anyio.fail_after(seconds):
        while not condition():  # noqa: ASYNC110
            await anyio.sleep(0.05)
    return time.monotonic() - start


@pytest.fixture
async def admin(stack: Stack) -> AsyncIterator[tuple[AdminClient, ExitStack]]:
    controlplane = stack.controlplane()
    with controlplane:
        client = await admin_client(stack)
        async with client:
            yield client, controlplane


async def test_a_revoked_key_stops_working_everywhere_within_two_seconds(
    stack: Stack, admin: tuple[AdminClient, ExitStack], tmp_path: Path
) -> None:
    client, _ = admin
    ports = [free_port(), free_port()]
    with ExitStack() as gateways:
        # They poll every five minutes, so only Redis can bring them changes in time.
        for number, port in enumerate(ports):
            gateways.enter_context(stack.gateway(port, tmp_path / f"snapshot-{number}"))
        key_id, key = await a_key(client, stack)
        await within(5, lambda: all(chat(port, key) == 200 for port in ports))

        await client.revoke_key(key_id)
        took = await within(2, lambda: all(chat(port, key) == 401 for port in ports))
    # Measured on each run, so that a slow machine shows up in the log.
    print(f"revoked on both gateways in {took:.2f}s")  # noqa: T201


async def test_without_redis_changes_arrive_by_polling(
    stack: Stack, provider: str, tmp_path: Path
) -> None:
    port = free_port()
    with stack.controlplane(redis=False):
        client = await admin_client(stack)
        async with client:
            key_id, key = await a_key(client, stack)
            with stack.gateway(port, tmp_path / "snapshot", redis=False, poll_seconds=1):
                await within(5, lambda: chat(port, key) == 200)
                await client.revoke_key(key_id)
                # One poll interval, and the time to compile, fetch and build.
                await within(3, lambda: chat(port, key) == 401)


def migrated(database_url: str) -> None:
    """Bring a new server's schema up to date, once Docker forwards its port."""
    for attempt in range(50):
        try:
            run_tallygate("migrate", TALLYGATE_CONTROLPLANE_DATABASE_URL=database_url)
        except AssertionError:
            if attempt == 49:
                raise
            time.sleep(0.2)
        else:
            return


async def test_traffic_survives_the_control_plane_and_postgres_stopping(
    stack: Stack, tmp_path: Path
) -> None:
    """With a Postgres of its own, so that stopping it leaves the other tests theirs."""
    with ExitStack() as outage:
        database_url = outage.enter_context(postgres_server()) + "/postgres"
        migrated(database_url)
        stack = dataclasses.replace(stack, database_url=database_url)
        controlplane = outage.enter_context(stack.controlplane())
        client = await admin_client(stack)
        port, kept = free_port(), tmp_path / "state" / "snapshot"
        with stack.gateway(port, kept):
            async with client:
                _, key = await a_key(client, stack)
            await within(5, lambda: chat(port, key) == 200)
            controlplane.close()
            outage.close()
            # Still serving, with the control plane and Postgres gone.
            assert chat(port, key) == 200
        assert kept.stat().st_mode & 0o777 == 0o600

        # Restarted during the outage, it is ready from disk.
        with stack.gateway(port, kept):
            assert chat(port, key) == 200
            models = httpx2.get(
                f"http://127.0.0.1:{port}/v1/models",
                headers={"authorization": f"Bearer {key}"},
                trust_env=False,
            )
            assert [model["id"] for model in models.json()["data"]] == ["chat"]


def files_for(stack: Stack, tmp_path: Path) -> Path:
    """Config files with a route to the fake provider, and the secret they name."""
    secret = tmp_path / "upstream-key"
    secret.write_text(secrets.token_urlsafe(16) + "\n")
    config = tmp_path / "config"
    config.mkdir()
    documents = [
        ("Credential", "fake", f"{{valueFrom: {{file: '{secret}'}}}}"),
        ("Provider", "fake", f"{{type: fake, baseUrl: '{stack.provider}/v1', credential: fake}}"),
        (
            "Deployment",
            "hello",
            "{provider: fake, upstreamModel: fake/tokens=3, capabilities: [chat],"
            " maxOutputTokens: 100, pricing: {inputUsdPerMillion: 0, outputUsdPerMillion: 0}}",
        ),
        ("Route", "chat", "{targets: [{deployment: hello}]}"),
        ("Team", "ads", "{}"),
        ("Project", "app", "{team: ads}"),
    ]
    (config / "config.yaml").write_text(
        "---\n".join(
            f"apiVersion: tallygate.dev/v1alpha1\nkind: {kind}\nmetadata: {{name: {name}}}\n"
            f"spec: {spec}\n"
            for kind, name, spec in documents
        )
    )
    return config


async def test_file_mode_reaches_gateways_and_a_broken_file_blocks_nothing(
    stack: Stack, tmp_path: Path
) -> None:
    config = files_for(stack, tmp_path)
    files = {
        "TALLYGATE_CONTROLPLANE_CONFIG_DIR": str(config),
        "TALLYGATE_CONTROLPLANE_CONFIG_POLL_SECONDS": "1",
    }
    port = free_port()
    with ExitStack() as running:
        # Started before bootstrap: it waits for the organisation, then loads the files.
        controlplane = running.enter_context(stack.controlplane(extra=files))
        client = await admin_client(stack)
        async with client:
            projects: list[UUID] = []

            async def loaded() -> None:
                with anyio.fail_after(10):
                    while not projects:
                        projects.extend(p.id for p in (await client.list_projects()).items)
                        await anyio.sleep(0.2)

            await loaded()
            issued = await client.create_key(NewKey(project_id=projects[0], name="app"))
            running.enter_context(stack.gateway(port, tmp_path / "snapshot"))
            await within(5, lambda: chat(port, issued.secret) == 200)

            with pytest.raises(AdminApiError) as refused:
                await client.create_team(NewTeam(name="search", spec=TeamSpec()))
            assert (refused.value.status, refused.value.type) == (409, "managed_by_files")

            (config / "more.yaml").write_text(
                "apiVersion: tallygate.dev/v1alpha1\nkind: Route\nmetadata: {name: more}\n"
                "spec: {targets: [{deployment: hello}]}\n"
            )
            await within(5, lambda: chat(port, issued.secret, "more") == 200)

            (config / "more.yaml").write_text("kind: [Route\n")
            controlplane.close()
            running.enter_context(stack.controlplane(extra=files))
            await client.revoke_key(issued.key.id)
            await within(2, lambda: chat(port, issued.secret) == 401)
