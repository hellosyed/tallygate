"""Serving from snapshots: building, swapping, polling and keeping them (ADR 0021)."""

from __future__ import annotations

import json
import logging
import random
import stat
import uuid
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from typing import TYPE_CHECKING, override

import anyio
import httpx2
import pytest
from pydantic import SecretStr

from tallygate.config import crypto, tokens
from tallygate.config.budget_state import BUDGET_STATE_PATH, BudgetState, SettledTotal
from tallygate.config.signing import InternalSecrets, generate_internal_secret
from tallygate.config.snapshot import Snapshot, SnapshotConfig, to_file
from tallygate.core.clock import SystemClock
from tallygate.core.errors import (
    InvalidRequestError,
    ModelNotFoundError,
    NotReadyError,
    RouteUnavailableError,
)
from tallygate.dataplane.app import Dataplane, _Holding
from tallygate.dataplane.auth import Authenticator
from tallygate.dataplane.runtime import Current, build_runtime
from tallygate.dataplane.snapshots import SIGNATURE_HEADER, SnapshotSource, listen_for_changes
from tallygate.providers.http import RawResponse, UpstreamClient, UpstreamRequest

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from tallygate.dataplane.runtime import Runtime

pytestmark = pytest.mark.anyio

ORG = uuid.UUID("01900000-0000-7000-8000-000000000001")
CREDENTIAL = uuid.UUID("01900000-0000-7000-8000-000000000002")
CLOCK = SystemClock()
PEPPER = tokens.Pepper.parse(tokens.generate_pepper())
AUTHENTICATOR = Authenticator(PEPPER, (), CLOCK)


def key_of(issued: tokens.Issued, **changes: object) -> dict[str, object]:
    """A key in the snapshot's JSON form."""
    return {
        "id": str(uuid.uuid4()),
        "prefix": issued.prefix,
        "secretHmac": PEPPER.digest("gateway key", issued.secret).hex(),
        "team": "team",
        "project": "project",
        "scopes": ["chat", "embeddings", "models:read"],
        "allowedRoutes": [],
        "ipAllowlist": [],
        "expiresAt": None,
        "lineage": [issued.prefix],
    } | changes


def ids() -> uuid.UUID:
    return uuid.uuid4()


def config(
    keyring: crypto.Keyring,
    *,
    routes: Mapping[str, Mapping[str, object]] | None = None,
    provider: str = "fake",
    extra: dict[str, object] | None = None,
) -> SnapshotConfig:
    sealed = crypto.seal(
        SecretStr("fake-secret"), org_id=ORG, credential_id=CREDENTIAL, keyring=keyring
    )
    deployment = {
        "provider": provider,
        "upstreamModel": "fake/hello",
        "capabilities": ["chat"],
        "maxOutputTokens": 100,
        "pricing": {"inputUsdPerMillion": "0", "outputUsdPerMillion": "0"},
    }
    found = routes if routes is not None else {"chat": {"targets": [{"deployment": "small"}]}}
    document = {
        "org": str(ORG),
        "keys": [],
        "credentials": [
            {
                "id": str(CREDENTIAL),
                "name": "key",
                "kekId": sealed.kek_id,
                "wrappedDek": sealed.wrapped_dek.hex(),
                "ciphertext": sealed.ciphertext.hex(),
            }
        ],
        "providers": [
            {
                "id": "01900000-0000-7000-8000-000000000010",
                "name": "fake",
                "spec": {"type": "fake", "baseUrl": "http://fake.test/v1", "credential": "key"},
            },
            {
                "id": "01900000-0000-7000-8000-000000000011",
                "name": "unknown",
                "spec": {"type": "nothing_like_it", "baseUrl": "http://fake.test/v1"},
            },
        ],
        "deployments": [
            {"id": "01900000-0000-7000-8000-000000000020", "name": "small", "spec": deployment},
            {
                "id": "01900000-0000-7000-8000-000000000021",
                "name": "off",
                "spec": deployment | {"enabled": False},
            },
            {
                "id": "01900000-0000-7000-8000-000000000022",
                "name": "elsewhere",
                "spec": deployment | {"provider": "unknown"},
            },
            {
                "id": "01900000-0000-7000-8000-000000000023",
                "name": "big",
                "spec": deployment | {"capabilities": ["chat", "embeddings"]},
            },
        ],
        "routes": [
            {"id": str(uuid.UUID(int=0x100 + number)), "name": name, "spec": spec}
            for number, (name, spec) in enumerate(sorted(found.items()))
        ],
        "policies": [],
        "rateLimits": [],
        "budgets": [],
    } | (extra or {})
    return SnapshotConfig.model_validate_json(json.dumps(document))


@pytest.fixture
def keyring() -> crypto.Keyring:
    return crypto.Keyring.parse(crypto.generate_key())


@pytest.fixture
def keys() -> InternalSecrets:
    return InternalSecrets.parse(generate_internal_secret())


class Client(UpstreamClient):
    """Counts how often it is closed, and never connects."""

    closed: list[Client]

    def __init__(self) -> None:
        self.open = True

    @override
    async def _open(self, request: UpstreamRequest, connect_timeout: float) -> RawResponse:
        raise RuntimeError("no requests in these tests")

    @override
    async def aclose(self) -> None:
        self.open = False


# Building


def test_routes_that_cannot_be_served_stay_with_their_route(
    keyring: crypto.Keyring, caplog: pytest.LogCaptureFixture
) -> None:
    routes: dict[str, Mapping[str, object]] = {
        "chat": {
            "targets": [
                {"deployment": "off"},
                {"deployment": "elsewhere"},
                {"deployment": "small", "priority": 2},
            ]
        },
        "weighted": {"strategy": "weighted", "targets": [{"deployment": "small"}]},
        "nothing": {"targets": [{"deployment": "off"}]},
        "unknown": {"targets": [{"deployment": "elsewhere"}]},
        "disabled": {"targets": [{"deployment": "small"}], "enabled": False},
    }
    runtime = build_runtime(Snapshot.of(config(keyring, routes=routes), 1), keyring, CLOCK)
    assert set(runtime.routes) == {"chat", "weighted"}
    # A target that cannot be set up is left out, and the route keeps the others.
    route = runtime.route("chat")
    assert list(route.targets) == ["small"]
    target = route.targets["small"]
    assert (target.endpoint.name, target.endpoint.credential) == ("fake", "fake-secret")
    assert target.deployment.model == "fake/hello"
    assert "route chat leaves out elsewhere" in caplog.text
    assert set(runtime.unavailable) == {"nothing", "unknown"}
    assert runtime.unavailable["nothing"] == "no deployment of it is enabled"
    assert "elsewhere: " in runtime.unavailable["unknown"]
    with pytest.raises(RouteUnavailableError):
        runtime.route("unknown")
    with pytest.raises(ModelNotFoundError):
        runtime.route("disabled")
    assert "route unknown cannot be served" in caplog.text


def test_a_route_orders_its_targets_for_what_is_asked(keyring: crypto.Keyring) -> None:
    routes = {"chat": {"targets": [{"deployment": "small", "priority": 2}, {"deployment": "big"}]}}
    snapshot = Snapshot.of(config(keyring, routes=routes), 1)
    route = build_runtime(snapshot, keyring, CLOCK).route("chat")
    assert [target.name for target in route.order("chat", random.random)] == ["big", "small"]
    assert [target.name for target in route.order("embeddings", random.random)] == ["big"]
    with pytest.raises(InvalidRequestError, match="'chat' does not support this"):
        route.order("tools", random.random)


def test_a_credential_that_cannot_be_decrypted(keyring: crypto.Keyring) -> None:
    other = crypto.Keyring.parse(crypto.generate_key())
    runtime = build_runtime(Snapshot.of(config(keyring), 1), other, CLOCK)
    assert runtime.routes == {}
    assert "credential key cannot be decrypted" in runtime.unavailable["chat"]
    assert "fake-secret" not in runtime.unavailable["chat"]


def test_what_is_not_enforced_yet_is_logged(
    keyring: crypto.Keyring, caplog: pytest.LogCaptureFixture
) -> None:
    budget = {
        "id": str(ids()),
        "name": "all",
        "spec": {"scope": {"org": True}, "period": "month", "limitUsd": "10"},
    }
    caplog.set_level(logging.WARNING)
    build_runtime(Snapshot.of(config(keyring, extra={"budgets": [budget]}), 1), keyring, CLOCK)
    assert "1 budgets are in the config but not applied yet" in caplog.text


# Swapping


def runtime_of(
    keyring: crypto.Keyring, version: int, routes: Mapping[str, Mapping[str, object]]
) -> Runtime:
    return build_runtime(Snapshot.of(config(keyring, routes=routes), version), keyring, CLOCK)


async def test_breakers_and_budgets_outlive_a_runtime(keyring: crypto.Keyring) -> None:
    current = Current(Client, CLOCK)
    both = {"targets": [{"deployment": "small"}, {"deployment": "big"}]}
    first = runtime_of(keyring, 1, {"chat": both, "other": both})
    await current.swap(first)
    small, big = (first.routes["chat"].targets[name].id for name in ("small", "big"))
    breaker, budget = current.health.breaker(small), current.health.budget(first.routes["chat"].id)
    removed = current.health.breaker(big)
    gone = current.health.budget(first.routes["other"].id)
    await current.swap(runtime_of(keyring, 2, {"chat": {"targets": [{"deployment": "small"}]}}))
    assert current.health.breaker(small) is breaker
    assert current.health.budget(first.routes["chat"].id) is budget
    assert current.health.budget(first.routes["other"].id) is not gone
    assert current.health.breaker(big) is not removed
    await current.aclose()


async def test_a_request_keeps_the_runtime_it_started_with(keyring: crypto.Keyring) -> None:
    clients: list[Client] = []

    def new_client() -> Client:
        clients.append(Client())
        return clients[-1]

    current = Current(new_client, CLOCK)
    with pytest.raises(NotReadyError):
        async with current.lease():
            pass
    first = runtime_of(keyring, 1, {"chat": {"targets": [{"deployment": "small"}]}})
    await current.swap(first)
    async with current.lease() as held:
        assert held is first
        # The provider goes away, but a request still uses it.
        await current.swap(runtime_of(keyring, 2, {}))
        assert current.runtime is not first
        assert [client.open for client in clients] == [True]
        async with current.lease() as newer:
            assert newer.routes == {}
    assert [client.open for client in clients] == [False]

    # A runtime is installed once.
    with pytest.raises(ValueError, match="installed once"):
        await current.swap(first)
    # A provider that stays keeps its client.
    await current.swap(runtime_of(keyring, 3, {"chat": {"targets": [{"deployment": "small"}]}}))
    await current.swap(runtime_of(keyring, 4, {"other": {"targets": [{"deployment": "small"}]}}))
    assert [client.open for client in clients] == [False, True]
    await current.aclose()
    assert not clients[1].open


# Polling and keeping


class ControlPlane:
    """A fake internal API that serves whatever snapshot it is given."""

    def __init__(self, keys: InternalSecrets) -> None:
        self.keys = keys
        self.data = b""
        self.signature = ""
        self.down = False
        self.asked: list[httpx2.Request] = []

    def serve(self, snapshot: Snapshot, *, signed_by: InternalSecrets | None = None) -> None:
        self.data = snapshot.canonical()
        self.signature = (signed_by or self.keys).sign(self.data)

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.asked.append(request)
        if self.down:
            raise httpx2.ConnectError("down")
        if request.headers.get("authorization") != f"Bearer {self.keys.token()}":
            return httpx2.Response(401)
        tag = '"' + json.loads(self.data)["sha256"] + '"'
        if request.headers.get("if-none-match") == tag:
            return httpx2.Response(304)
        return httpx2.Response(200, content=self.data, headers={SIGNATURE_HEADER: self.signature})


def source(
    keys: InternalSecrets, keyring: crypto.Keyring, plane: ControlPlane, path: Path | None
) -> SnapshotSource:
    return SnapshotSource(
        url="http://controlplane.test:8082",
        secrets=keys,
        current=Current(Client, CLOCK),
        build=lambda snapshot: build_runtime(snapshot, keyring, CLOCK),
        path=path,
        poll_seconds=0.05,
        transport=httpx2.MockTransport(plane.handle),
    )


async def test_polls_swap_and_keep(
    keys: InternalSecrets, keyring: crypto.Keyring, tmp_path: Path
) -> None:
    plane = ControlPlane(keys)
    plane.serve(Snapshot.of(config(keyring), 1))
    kept = tmp_path / "state" / "snapshot"
    polling = source(keys, keyring, plane, kept)
    assert await polling.poll()
    assert polling.current.runtime is not None
    assert set(polling.current.runtime.routes) == {"chat"}
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert kept.read_bytes() == to_file(plane.data, plane.signature)

    # Nothing new: the If-None-Match matches.
    assert not await polling.poll()
    assert plane.asked[-1].headers["if-none-match"] == f'"{polling.snapshot.sha256}"'  # type: ignore[union-attr]

    newer = config(keyring, routes={"other": {"targets": [{"deployment": "small"}]}})
    plane.serve(Snapshot.of(newer, 2))
    assert await polling.poll()
    assert set(polling.current.runtime.routes) == {"other"}


@pytest.mark.parametrize("problem", ["older", "same version", "unsigned", "other secret"])
async def test_refused_snapshots_leave_the_old_one(
    keys: InternalSecrets,
    keyring: crypto.Keyring,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    problem: str,
) -> None:
    plane = ControlPlane(keys)
    plane.serve(Snapshot.of(config(keyring), 5))
    kept = tmp_path / "snapshot"
    polling = source(keys, keyring, plane, kept)
    assert await polling.poll()
    before, on_disk = polling.current.runtime, kept.read_bytes()

    other = config(keyring, routes={"other": {"targets": [{"deployment": "small"}]}})
    if problem == "older":
        plane.serve(Snapshot.of(other, 4))
    elif problem == "same version":
        plane.serve(Snapshot.of(other, 5))
    elif problem == "unsigned":
        plane.serve(Snapshot.of(other, 6))
        plane.signature = ""
    else:
        plane.serve(
            Snapshot.of(other, 6), signed_by=InternalSecrets.parse(generate_internal_secret())
        )
    assert not await polling.poll()
    assert polling.current.runtime is before
    assert kept.read_bytes() == on_disk
    assert "refused" in caplog.text


async def test_a_restart_while_the_control_plane_is_down(
    keys: InternalSecrets, keyring: crypto.Keyring, tmp_path: Path
) -> None:
    plane = ControlPlane(keys)
    plane.serve(Snapshot.of(config(keyring), 3))
    kept = tmp_path / "snapshot"
    assert await source(keys, keyring, plane, kept).poll()

    plane.down = True
    restarted = source(keys, keyring, plane, kept)
    assert not await restarted.poll()
    assert restarted.current.runtime is None
    assert await restarted.load_from_disk()
    assert restarted.snapshot is not None
    assert restarted.snapshot.version == 3

    # Back up, with a newer version.
    plane.down = False
    plane.serve(Snapshot.of(config(keyring, routes={}), 4))
    assert await restarted.poll()


async def test_a_tampered_file_is_not_used(
    keys: InternalSecrets, keyring: crypto.Keyring, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    plane = ControlPlane(keys)
    plane.serve(Snapshot.of(config(keyring), 3))
    kept = tmp_path / "snapshot"
    assert await source(keys, keyring, plane, kept).poll()
    kept.write_bytes(kept.read_bytes().replace(b'"version":3', b'"version":9'))
    restarted = source(keys, keyring, plane, kept)
    assert not await restarted.load_from_disk()
    assert "the kept snapshot is not used" in caplog.text
    assert not await source(keys, keyring, plane, tmp_path / "missing").load_from_disk()
    assert not await source(keys, keyring, plane, None).load_from_disk()


async def test_run_polls_again_when_asked(keys: InternalSecrets, keyring: crypto.Keyring) -> None:
    plane = ControlPlane(keys)
    plane.serve(Snapshot.of(config(keyring), 1))
    polling = source(keys, keyring, plane, None)
    polling.poll_seconds = 60
    async with anyio.create_task_group() as group:
        group.start_soon(polling.run)
        with anyio.fail_after(5):
            while polling.snapshot is None:  # noqa: ASYNC110
                await anyio.sleep(0.01)
            plane.serve(Snapshot.of(config(keyring, routes={}), 2))
            polling.poll_now()
            while polling.snapshot.version != 2:  # noqa: ASYNC110
                await anyio.sleep(0.01)
        group.cancel_scope.cancel()


async def test_ready_only_with_a_snapshot(keyring: crypto.Keyring) -> None:
    current = Current(Client, CLOCK)
    app = Dataplane(current, AUTHENTICATOR, max_request_bytes=1000).app()
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://gateway.test"
    ) as client:
        assert (await client.get("/readyz")).status_code == 503
        waiting = await client.get("/v1/models")
        assert (waiting.status_code, waiting.json()["error"]["code"]) == (503, "not_ready")
        routes: dict[str, Mapping[str, object]] = {
            "chat": {"targets": [{"deployment": "small"}]},
            "unknown": {"targets": [{"deployment": "elsewhere"}]},
        }
        issued = tokens.issue("gateway key")
        found = config(keyring, routes=routes, extra={"keys": [key_of(issued)]})
        await current.swap(build_runtime(Snapshot.of(found, 1), keyring, CLOCK))
        assert (await client.get("/readyz")).status_code == 200
        body = {"model": "unknown", "messages": [{"role": "user", "content": "hi"}]}
        headers = {"authorization": f"Bearer {issued.text}"}
        answer = await client.post("/v1/chat/completions", json=body, headers=headers)
        assert (answer.status_code, answer.json()["error"]["code"]) == (503, "route_unavailable")


async def test_a_stream_holds_its_runtime_until_it_ends() -> None:

    events: list[str] = []
    stack = AsyncExitStack()
    stack.callback(events.append, "released")

    async def app(scope: object, receive: object, send: object) -> None:
        events.append("streaming")

    await _Holding(app, stack)({}, None, None)  # type: ignore[arg-type]
    assert events == ["streaming", "released"]


async def test_a_disk_that_cannot_be_written_does_not_stop_a_swap(
    keys: InternalSecrets, keyring: crypto.Keyring, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    plane = ControlPlane(keys)
    plane.serve(Snapshot.of(config(keyring), 1))
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("")
    polling = source(keys, keyring, plane, blocker / "snapshot")
    assert await polling.poll()
    assert polling.current.runtime is not None
    assert "cannot keep the snapshot on disk" in caplog.text

    # Once the disk can be written, the next poll keeps it, though nothing is new.
    blocker.unlink()
    blocker.mkdir()
    assert not await polling.poll()
    assert (blocker / "snapshot").read_bytes() == to_file(plane.data, plane.signature)


def source_of_polls() -> SnapshotSource:
    keys = InternalSecrets.parse(generate_internal_secret())
    return SnapshotSource(
        url="http://controlplane.test:8082",
        secrets=keys,
        current=Current(Client, CLOCK),
        build=lambda snapshot: pytest.fail("no snapshots here"),
        path=None,
    )


class Broken:
    def __init__(self) -> None:
        self.tries = 0

    def pubsub(self) -> object:
        self.tries += 1
        raise RuntimeError("a bug")


async def test_a_bug_does_not_stop_the_listener(caplog: pytest.LogCaptureFixture) -> None:
    broken = Broken()
    with anyio.move_on_after(0.5):
        await listen_for_changes(broken, source_of_polls(), max_delay=0.01)  # type: ignore[arg-type]
    assert broken.tries > 1
    assert "listening for config changes failed" in caplog.text


async def test_settled_budgets_are_polled_too(
    keys: InternalSecrets, keyring: crypto.Keyring
) -> None:
    state = BudgetState(
        totals=(
            SettledTotal(
                budget=uuid.UUID(int=1),
                period_start=datetime(2027, 1, 1, tzinfo=UTC),
                spent_micros=5,
            ),
        )
    )
    data = state.to_json()
    answers = [
        httpx2.Response(200, content=data, headers={SIGNATURE_HEADER: keys.sign(data)}),
        httpx2.Response(200, content=data, headers={SIGNATURE_HEADER: "wrong"}),
        httpx2.Response(200, content=data),
        httpx2.Response(503),
    ]
    asked: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        asked.append(request)
        if not answers:
            raise httpx2.ConnectError("down")
        return answers.pop(0)

    told: list[BudgetState] = []
    polling = source(keys, keyring, ControlPlane(keys), None)
    polling.transport = httpx2.MockTransport(handle)
    await polling.poll_budgets()
    assert asked == []
    polling.on_budgets = told.append
    for _ in range(5):
        await polling.poll_budgets()
    assert told == [state]
    assert {request.url.path for request in asked} == {BUDGET_STATE_PATH}
    assert {request.headers["authorization"] for request in asked} == {f"Bearer {keys.token()}"}
