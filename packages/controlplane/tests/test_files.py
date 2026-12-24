"""Loading a directory of config documents into the store (ADR 0022)."""

from __future__ import annotations

import dataclasses
import shutil
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import pytest

from tallygate.config import crypto, tokens
from tallygate.config.crypto import Keyring, generate_key
from tallygate.config.directory import read_config_files
from tallygate.controlplane.files import LoadError, load_once, watch_files
from tallygate.controlplane.snapshots import compile_config, every
from tallygate.store import records
from tallygate.store.database import connect
from tallygate.store.repositories import OrgScope

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

    from tallygate.controlplane.context import Services

    from .conftest import Seed

pytestmark = [pytest.mark.integration, pytest.mark.anyio]

EXAMPLE = Path(__file__).parents[3] / "examples" / "config" / "acme.yaml"
VERSION = "apiVersion: tallygate.dev/v1alpha1\n"


def doc(kind: str, name: str, spec: str = "{}") -> str:
    return f"{VERSION}kind: {kind}\nmetadata: {{name: {name}}}\nspec: {spec}\n---\n"


TEAM = doc("Team", "search")
PROJECT = doc("Project", "app", "{team: search}")


def provider(name: str) -> str:
    return doc("Provider", name, f"{{type: openai_compatible, baseUrl: 'https://{name}.example'}}")


def deployment(provider: str) -> str:
    return doc(
        "Deployment",
        "small",
        f"{{provider: {provider}, upstreamModel: m, capabilities: [chat],"
        " maxOutputTokens: 100, pricing: {inputUsdPerMillion: 1, outputUsdPerMillion: 2}}",
    )


ROUTE = doc("Route", "chat", "{targets: [{deployment: small}]}")


@pytest.fixture
async def org(seed: Seed) -> UUID:
    org_id = seed.services.ids.new()
    added = await seed.scope(org_id).organization.add(
        records.Organization(id=org_id, name="Acme", slug="acme")
    )
    return added.id


@pytest.fixture
def config(tmp_path: Path) -> Path:
    directory = tmp_path / "config"
    directory.mkdir()
    return directory


def write(directory: Path, text: str, name: str = "config.yaml") -> None:
    (directory / name).write_text(text)


async def load(services: Services, directory: Path, *, prune: bool = False) -> int:
    changes = await load_once(services, read_config_files(directory), prune=prune)
    assert changes is not None
    return changes


@dataclasses.dataclass(frozen=True)
class State:
    """What a load must leave alone when the files are the same."""

    audit_events: int
    versions: dict[tuple[str, str], int]
    snapshot: str


async def state(connection: AsyncConnection, org: UUID) -> State:
    store = OrgScope(connection, org)
    versions: dict[tuple[str, str], int] = {}
    for kind in (
        "teams",
        "projects",
        "credentials",
        "providers",
        "deployments",
        "routes",
        "policies",
        "rate_limits",
        "budgets",
    ):
        for row in await every(getattr(store, kind).list):
            versions[kind, row.name] = row.version
    events = await every(store.audit_log.list)
    return State(len(events), versions, (await compile_config(store)).sha256())


async def events(connection: AsyncConnection, org: UUID) -> list[records.AuditEvent]:
    return await every(OrgScope(connection, org).audit_log.list)


async def test_the_example_loads_and_loading_it_again_changes_nothing(
    services: Services,
    connection: AsyncConnection,
    org: UUID,
    config: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-example")
    shutil.copy(EXAMPLE, config / "acme.yaml")
    assert await load(services, config) > 0
    first = await state(connection, org)
    assert {name for _, name in first.versions} >= {"search", "autocomplete", "chat-default"}
    write(config, "# a comment changes the fingerprint, not the config\n", "notes.yaml")
    assert await load(services, config) == 0
    assert await state(connection, org) == first


async def test_changes_are_recorded_as_the_system(
    services: Services, connection: AsyncConnection, org: UUID, config: Path
) -> None:
    write(config, TEAM)
    assert await load(services, config) == 1
    [event] = await events(connection, org)
    assert (event.actor_type, event.actor_id, event.ip) == ("system", None, None)
    assert (event.action, event.target_type) == ("create team", "team")
    assert event.after is not None
    assert event.after["name"] == "search"


async def test_a_change_updates_and_a_removal_deletes(
    services: Services, connection: AsyncConnection, org: UUID, config: Path
) -> None:
    write(config, TEAM + doc("Team", "ads"))
    await load(services, config)
    write(config, doc("Team", "search", "{displayName: Search}"))
    assert await load(services, config) == 2
    store = OrgScope(connection, org)
    [team] = await every(store.teams.list)
    assert (team.name, team.display_name, team.version) == ("search", "Search", 2)
    assert [event.action for event in await events(connection, org)][-2:] == [
        "update team",
        "delete team",
    ]


async def test_an_error_in_the_last_document_changes_nothing(
    services: Services, connection: AsyncConnection, org: UUID, config: Path
) -> None:
    """A provider at a private address is refused when it is saved, as in the admin API."""
    write(config, TEAM, "a.yaml")
    write(
        config,
        doc("Provider", "inside", "{type: openai_compatible, baseUrl: 'http://10.0.0.1'}"),
        "b.yaml",
    )
    with pytest.raises(LoadError, match=r"b\.yaml, document 1: .*the gateway would refuse it"):
        await load_once(services, read_config_files(config), prune=False)
    assert await every(OrgScope(connection, org).teams.list) == []
    assert await events(connection, org) == []


async def test_a_deployment_moves_and_its_old_provider_goes_in_one_load(
    services: Services, connection: AsyncConnection, org: UUID, config: Path
) -> None:
    write(config, provider("old") + deployment("old") + ROUTE)
    await load(services, config)
    write(config, provider("new") + deployment("new") + ROUTE)
    assert await load(services, config) == 3
    store = OrgScope(connection, org)
    [kept] = await every(store.providers.list)
    [moved] = await every(store.deployments.list)
    assert (kept.name, moved.provider_id) == ("new", kept.id)


async def test_a_route_and_a_policy_keep_their_targets_and_bindings(
    services: Services, connection: AsyncConnection, org: UUID, config: Path
) -> None:
    policy = doc(
        "Policy",
        "pii",
        "{plugin: pii, config: {detect: [card_number]}, bindings: [{scope: {team: search}}]}",
    )
    write(config, TEAM + provider("up") + deployment("up") + ROUTE + policy)
    await load(services, config)
    store = OrgScope(connection, org)
    [route] = await every(store.routes.list)
    [policy_row] = await every(store.policies.list)
    assert len(await store.route_targets.list(route.id)) == 1
    [binding] = await store.policy_bindings.list(policy_row.id)
    assert binding.scope_type == "team"


def credential(path: Path) -> str:
    return doc("Credential", "upstream", f"{{valueFrom: {{file: '{path}'}}}}")


async def sealed(connection: AsyncConnection, org: UUID) -> records.Credential:
    [row] = await every(OrgScope(connection, org).credentials.list)
    return row


def unsealed(row: records.Credential, org: UUID, keyring: Keyring) -> str:
    box = crypto.Sealed(row.ciphertext, row.wrapped_dek, row.kek_id)
    secret = crypto.unseal(box, org_id=org, credential_id=row.id, keyring=keyring)
    return secret.get_secret_value()


async def test_a_secret_is_sealed_again_only_when_it_changes(
    services: Services, connection: AsyncConnection, org: UUID, config: Path, tmp_path: Path
) -> None:
    secret = tmp_path / "secret"
    secret.write_text("sk-one\n")
    write(config, credential(secret))
    await load(services, config)
    first = await sealed(connection, org)
    assert unsealed(first, org, services.keyring) == "sk-one"
    write(config, credential(secret) + TEAM)
    assert await load(services, config) == 1
    assert await sealed(connection, org) == first
    secret.write_text("sk-two\n")
    assert await load(services, config) == 1
    second = await sealed(connection, org)
    assert (second.version, second.rotated_at is not None) == (2, True)
    assert unsealed(second, org, services.keyring) == "sk-two"
    assert (await events(connection, org))[-1].action == "replace credential secret"


async def test_a_secret_that_cannot_be_unsealed_is_sealed_again(
    services: Services, connection: AsyncConnection, org: UUID, config: Path, tmp_path: Path
) -> None:
    """Its key-encryption key is gone, so the file is the only copy left."""
    secret = tmp_path / "secret"
    secret.write_text("sk-one")
    write(config, credential(secret))
    await load(services, config)
    other = dataclasses.replace(services, keyring=Keyring.parse(generate_key()))
    assert await load(other, config) == 1
    assert unsealed(await sealed(connection, org), org, other.keyring) == "sk-one"


async def key(
    seed: Seed, org: UUID, *, revoked: bool = False, rotated_from: UUID | None = None
) -> records.ApiKey:
    store = seed.scope(org)
    [project] = await store.projects.list(where={"name": "app"}, limit=1)
    issued = tokens.issue("gateway key")
    added: records.ApiKey = await store.api_keys.add(
        records.ApiKey(
            id=seed.services.ids.new(),
            project_id=project.id,
            name="app",
            prefix=issued.prefix,
            secret_hmac=seed.services.pepper.digest("gateway key", issued.secret),
            revoked_at=datetime.now(UTC) if revoked else None,
            rotated_from_id=rotated_from,
        )
    )
    return added


async def test_a_project_with_keys_is_not_removed_without_prune(
    services: Services, connection: AsyncConnection, seed: Seed, org: UUID, config: Path
) -> None:
    write(config, TEAM + PROJECT)
    await load(services, config)
    await key(seed, org)
    await key(seed, org, revoked=True)
    write(config, TEAM)
    with pytest.raises(
        LoadError,
        match=r"project 'app'.* 1 active and 1 revoked gateway key.*"
        r"TALLYGATE_CONTROLPLANE_CONFIG_PRUNE",
    ):
        await load(services, config)
    assert len(await every(OrgScope(connection, org).projects.list)) == 1


async def test_a_project_with_only_revoked_keys_is_not_removed_without_prune(
    services: Services, seed: Seed, org: UUID, config: Path
) -> None:
    """Revoked keys stay in the store for the record."""
    write(config, TEAM + PROJECT)
    await load(services, config)
    await key(seed, org, revoked=True)
    write(config, TEAM)
    with pytest.raises(LoadError, match=r"0 active and 1 revoked"):
        await load(services, config)


async def test_prune_deletes_the_keys_with_the_project(
    services: Services, connection: AsyncConnection, seed: Seed, org: UUID, config: Path
) -> None:
    write(config, TEAM + PROJECT)
    await load(services, config)
    old = await key(seed, org, revoked=True)
    await key(seed, org, rotated_from=old.id)
    write(config, TEAM)
    assert await load(services, config, prune=True) == 3
    store = OrgScope(connection, org)
    assert await every(store.api_keys.list) == []
    assert await every(store.projects.list) == []
    assert [event.action for event in await events(connection, org)][-3:] == [
        "delete key",
        "delete key",
        "delete project",
    ]


async def test_prune_stops_at_a_key_that_a_budget_names(
    services: Services, seed: Seed, org: UUID, config: Path
) -> None:
    write(config, TEAM + PROJECT)
    await load(services, config)
    named = await key(seed, org)
    budget = doc(
        "Budget", "cap", f"{{scope: {{key: {named.prefix}}}, period: month, limitUsd: 10}}"
    )
    write(config, TEAM + PROJECT + budget)
    await load(services, config)
    write(config, TEAM + budget)
    with pytest.raises(LoadError, match=rf"key {named.prefix} .*still apply"):
        await load(services, config, prune=True)


async def test_alert_sinks_are_skipped(
    services: Services, org: UUID, config: Path, caplog: pytest.LogCaptureFixture
) -> None:
    sink = doc("AlertSink", "mail", "{type: email, to: [ops@acme.example]}")
    write(config, TEAM + sink)
    assert await load(services, config) == 1
    assert "AlertSink" in caplog.text


async def test_before_bootstrap_there_is_nothing_to_load(services: Services, config: Path) -> None:
    write(config, TEAM)
    assert await load_once(services, read_config_files(config), prune=False) is None


@dataclasses.dataclass
class Committed:
    """A store whose transactions commit, as the watcher's own do in production."""

    engine: AsyncEngine
    org: UUID
    services: Services
    told: int = 0

    async def announce(self) -> None:
        self.told += 1


@pytest.fixture
async def committed(engine: AsyncEngine, services: Services) -> AsyncIterator[Committed]:
    guarded = connect(engine.url.render_as_string(hide_password=False))
    org_id = services.ids.new()
    async with guarded.begin() as opened:
        await OrgScope(opened, org_id).organization.add(
            records.Organization(id=org_id, name="Acme", slug="acme")
        )
    found = Committed(guarded, org_id, services)
    found.services = dataclasses.replace(
        services, transaction=guarded.begin, announce=found.announce
    )
    yield found
    await guarded.dispose()


async def until(check: Callable[[], bool]) -> None:
    with anyio.fail_after(10):
        while not check():  # noqa: ASYNC110 - it polls state that another task changes.
            await anyio.sleep(0.02)


async def test_the_watcher_loads_changes_and_retries_what_failed(
    committed: Committed, config: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A failure can clear without a change to the files, so it is tried again at every check."""
    write(config, TEAM + PROJECT)
    watch = partial(watch_files, committed.services, config, prune=False, every_seconds=0.02)
    async with anyio.create_task_group() as group:
        group.start_soon(watch)
        await until(lambda: committed.told == 1)
        async with committed.engine.begin() as opened:
            [project] = await OrgScope(opened, committed.org).projects.list()
            issued = tokens.issue("gateway key")
            blocking = await OrgScope(opened, committed.org).api_keys.add(
                records.ApiKey(
                    id=committed.services.ids.new(),
                    project_id=project.id,
                    name="app",
                    prefix=issued.prefix,
                    secret_hmac=committed.services.pepper.digest("gateway key", issued.secret),
                )
            )
        write(config, TEAM)
        await until(lambda: "still has 1 active" in caplog.text)
        await anyio.sleep(0.2)
        assert committed.told == 1
        assert caplog.text.count("still has 1 active") == 1, "logged once, not at every check"
        async with committed.engine.begin() as opened:
            await OrgScope(opened, committed.org).api_keys.delete(blocking.id)
        await until(lambda: committed.told == 2)
        await anyio.sleep(0.2)
        assert committed.told == 2, "no announcement while nothing changes"
        group.cancel_scope.cancel()
    async with committed.engine.begin() as opened:
        assert await OrgScope(opened, committed.org).projects.list() == []


async def test_a_policy_with_bindings_in_any_order_settles(
    services: Services, connection: AsyncConnection, org: UUID, config: Path
) -> None:
    """The store keeps bindings in an order of its own; loading again must not see a change."""
    policy = doc(
        "Policy",
        "pii",
        "{plugin: pii, config: {}, bindings: "
        "[{scope: {project: app}}, {scope: {org: true}}, {scope: {team: search}}]}",
    )
    write(config, TEAM + PROJECT + policy)
    await load(services, config)
    first = await state(connection, org)
    write(config, "# again\n", "notes.yaml")
    assert await load(services, config) == 0
    assert await state(connection, org) == first


async def test_alert_sinks_are_not_reported_by_a_load_that_fails(
    services: Services, org: UUID, config: Path, caplog: pytest.LogCaptureFixture
) -> None:
    sink = doc("AlertSink", "mail", "{type: email, to: [ops@acme.example]}")
    inside = doc("Provider", "inside", "{type: openai_compatible, baseUrl: 'http://10.0.0.1'}")
    write(config, sink + inside)
    with pytest.raises(LoadError):
        await load(services, config)
    assert "AlertSink" not in caplog.text


async def test_the_watcher_reports_a_problem_again_after_the_files_were_fixed(
    committed: Committed, config: Path, caplog: pytest.LogCaptureFixture
) -> None:
    write(config, TEAM)
    watch = partial(watch_files, committed.services, config, prune=False, every_seconds=0.02)
    complaint = "cannot load the config files"
    async with anyio.create_task_group() as group:
        group.start_soon(watch)
        await until(lambda: committed.told == 1)
        write(config, "kind: [Team\n", "broken.yaml")
        await until(lambda: caplog.text.count(complaint) == 1)
        (config / "broken.yaml").unlink()
        await anyio.sleep(0.2)
        write(config, "kind: [Team\n", "broken.yaml")
        await until(lambda: caplog.text.count(complaint) == 2)
        group.cancel_scope.cancel()
    assert committed.told == 1
