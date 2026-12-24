"""What the gateway serves from, built whole from a snapshot and swapped in one step (ADR 0021).

A request takes the current runtime once, at its start, and keeps it to its end, also while it
streams. A provider's client is shared by every runtime that has the provider, and is closed
only once no runtime that a request still holds needs it.
"""

from __future__ import annotations

import logging
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from tallygate.config import crypto
from tallygate.core.errors import ModelNotFoundError, NotReadyError, RouteUnavailableError
from tallygate.providers.adapter import Deployment as UpstreamDeployment
from tallygate.providers.adapter import Endpoint
from tallygate.providers.http import Timeouts
from tallygate.providers.param_support import Handling, ParamSupport
from tallygate.providers.registry import UnknownProviderError, adapter_type

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Mapping
    from datetime import datetime
    from uuid import UUID

    from tallygate.config.documents import Capability, DeploymentSpec, ProviderSpec, RouteSpec
    from tallygate.config.snapshot import Entry, Snapshot, SnapshotCredential, SnapshotKey
    from tallygate.core.clock import Clock
    from tallygate.providers.adapter import ProviderAdapter
    from tallygate.providers.http import UpstreamClient

logger = logging.getLogger(__name__)


class RouteError(Exception):
    """A route that cannot be served. The message says why and holds no secret."""


@dataclass(frozen=True, slots=True)
class Target:
    """Where requests for one model alias go."""

    adapter: type[ProviderAdapter]
    endpoint: Endpoint
    deployment: UpstreamDeployment
    capabilities: frozenset[Capability]
    param_support: ParamSupport


@dataclass(frozen=True, slots=True)
class Runtime:
    targets: Mapping[str, Target]
    """By model alias: the routes that are enabled and could be set up."""
    unavailable: Mapping[str, str]
    """Routes that could not be set up, and why."""
    keys: Mapping[str, SnapshotKey]
    """By prefix."""
    loaded_at: datetime
    version: int | None = None
    sha256: str | None = None
    adapters: dict[str, ProviderAdapter] = field(default_factory=dict)
    """By provider name, made when the runtime is first used."""

    def target(self, alias: str) -> Target:
        found = self.targets.get(alias)
        if found is not None:
            return found
        if alias in self.unavailable:
            raise RouteUnavailableError(f"The model '{alias[:100]}' cannot be used right now.")
        raise ModelNotFoundError(f"The model '{alias[:100]}' does not exist.")

    @property
    def providers(self) -> set[str]:
        return {target.endpoint.name for target in self.targets.values()}


class Current:
    """The runtime that new requests get, and the clients that runtimes share."""

    def __init__(
        self,
        new_client: Callable[[], UpstreamClient],
        clock: Clock,
        runtime: Runtime | None = None,
    ) -> None:
        self._new_client = new_client
        self._clock = clock
        self._runtime: Runtime | None = None
        self._clients: dict[str, UpstreamClient] = {}
        self._held: Counter[int] = Counter()
        self._retired: dict[int, Runtime] = {}
        if runtime is not None:
            self._install(runtime)

    @property
    def runtime(self) -> Runtime | None:
        return self._runtime

    async def swap(self, runtime: Runtime) -> None:
        old = self._runtime
        self._install(runtime)
        if old is not None:
            self._retired[id(old)] = old
            await self._close_unused()

    def _install(self, runtime: Runtime) -> None:
        # Its adapters hold this holder's clients, which close when no runtime needs them.
        if runtime.adapters:
            raise ValueError("a runtime can be installed once; build a new one")
        for target in runtime.targets.values():
            name = target.endpoint.name
            if name not in self._clients:
                self._clients[name] = self._new_client()
            runtime.adapters.setdefault(
                name, target.adapter(target.endpoint, self._clients[name], self._clock)
            )
        self._runtime = runtime

    @asynccontextmanager
    async def lease(self) -> AsyncIterator[Runtime]:
        """The current runtime, kept until the block ends."""
        runtime = self._runtime
        if runtime is None:
            raise NotReadyError("The gateway has no configuration yet.")
        self._held[id(runtime)] += 1
        try:
            yield runtime
        finally:
            self._held[id(runtime)] -= 1
            if not self._held[id(runtime)]:
                del self._held[id(runtime)]
                await self._close_unused()

    def adapter(self, runtime: Runtime, target: Target) -> ProviderAdapter:
        return runtime.adapters[target.endpoint.name]

    async def _close_unused(self) -> None:
        for key in [key for key in self._retired if key not in self._held]:
            del self._retired[key]
        needed = set().union(
            *(runtime.providers for runtime in self._retired.values()),
            self._runtime.providers if self._runtime is not None else set(),
        )
        for name in [name for name in self._clients if name not in needed]:
            await self._clients.pop(name).aclose()

    async def aclose(self) -> None:
        for client in self._clients.values():
            await client.aclose()
        self._clients.clear()


def build_runtime(snapshot: Snapshot, keyring: crypto.Keyring, clock: Clock) -> Runtime:
    """A runtime for a snapshot. A route that cannot be set up is unavailable, not an error."""
    config = snapshot.config
    parts = _Parts(
        providers={entry.name: entry for entry in config.providers},
        deployments={entry.name: entry for entry in config.deployments},
        credentials={entry.name: entry for entry in config.credentials},
        keyring=keyring,
        org=config.org,
    )
    targets: dict[str, Target] = {}
    unavailable: dict[str, str] = {}
    for route in config.routes:
        if not route.spec.enabled:
            continue
        try:
            targets[route.name] = _target(route, parts)
        except RouteError as error:
            unavailable[route.name] = str(error)
            logger.warning("route %s cannot be served: %s", route.name, error)
    _warn_about_what_is_not_enforced(snapshot)
    return Runtime(
        targets=targets,
        unavailable=unavailable,
        keys={key.prefix: key for key in config.keys},
        loaded_at=clock.now(),
        version=snapshot.version,
        sha256=snapshot.sha256,
    )


@dataclass(frozen=True, slots=True)
class _Parts:
    providers: Mapping[str, Entry[ProviderSpec]]
    deployments: Mapping[str, Entry[DeploymentSpec]]
    credentials: Mapping[str, SnapshotCredential]
    keyring: crypto.Keyring = field(repr=False)
    org: UUID


def _target(route: Entry[RouteSpec], parts: _Parts) -> Target:
    spec = route.spec
    if spec.strategy != "priority":
        raise RouteError(f"the {spec.strategy} strategy is not supported yet")
    for target in sorted(spec.targets, key=lambda target: target.priority):
        deployment = parts.deployments.get(target.deployment)
        if deployment is not None and deployment.spec.enabled:
            break
    else:
        raise RouteError("no deployment of it is enabled")
    provider = parts.providers.get(deployment.spec.provider)
    if provider is None:
        raise RouteError(f"its provider {deployment.spec.provider} is missing")
    try:
        adapter = adapter_type(provider.spec.type)
    except UnknownProviderError as error:
        raise RouteError(str(error)) from None
    base_url = provider.spec.base_url or adapter.default_base_url
    if base_url is None:
        raise RouteError(f"provider {provider.name} needs a baseUrl")
    secret = None
    if provider.spec.credential is not None:
        secret = _secret(parts.credentials.get(provider.spec.credential), parts.keyring, parts.org)
    settings = provider.spec.settings
    timeouts = spec.timeouts
    return Target(
        adapter=adapter,
        endpoint=Endpoint(
            name=provider.name,
            base_url=base_url.rstrip("/"),
            credential=secret,
            organization=settings.organization,
            api_version=settings.api_version,
            headers=settings.extra_headers,
        ),
        deployment=UpstreamDeployment(
            model=deployment.spec.upstream_model,
            timeouts=Timeouts(
                connect=timeouts.connect_ms / 1000,
                first_byte=timeouts.first_byte_ms / 1000,
                idle=timeouts.idle_ms / 1000,
                total=timeouts.total_ms / 1000,
            ),
            max_output_tokens=deployment.spec.max_output_tokens,
        ),
        capabilities=frozenset(deployment.spec.capabilities),
        param_support=adapter.param_support.override(
            {name: Handling(how) for name, how in deployment.spec.param_support.items()}
        ),
    )


def _secret(found: SnapshotCredential | None, keyring: crypto.Keyring, org: UUID) -> str:
    if found is None:
        raise RouteError("its provider's credential is missing")
    sealed = crypto.Sealed(
        bytes.fromhex(found.ciphertext), bytes.fromhex(found.wrapped_dek), found.kek_id
    )
    try:
        opened = crypto.unseal(sealed, org_id=org, credential_id=found.id, keyring=keyring)
    except crypto.CredentialError as error:
        raise RouteError(f"credential {found.name} cannot be decrypted: {error}") from None
    return opened.get_secret_value()


def _warn_about_what_is_not_enforced(snapshot: Snapshot) -> None:
    config = snapshot.config
    for kind, count in (
        ("rate limits", len(config.rate_limits)),
        ("budgets", len(config.budgets)),
        ("policies", len(config.policies)),
        ("routes with a cache", sum(route.spec.cache.enabled for route in config.routes)),
    ):
        if count:
            logger.warning("%d %s are in the config but not applied yet", count, kind)
