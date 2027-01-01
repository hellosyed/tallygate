"""Settings of the data plane, read from the environment."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from pydantic import (
    AnyHttpUrl,
    BeforeValidator,
    Field,
    IPvAnyNetwork,
    PositiveInt,
    SecretStr,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from tallygate.config.types import SecretSource, comma_separated
from tallygate.routing.health import BreakerRules, BudgetRules


class DataplaneSettings(BaseSettings):
    """The process that serves `/v1/*`, started with `tallygate dataplane`."""

    model_config = SettingsConfigDict(
        env_prefix="TALLYGATE_DATAPLANE_", frozen=True, use_attribute_docstrings=True
    )

    control_plane_url: AnyHttpUrl
    """The control plane's internal API, such as `http://controlplane:8082`, to get config
    snapshots from."""
    snapshot_file: Path | None = None
    """Where to keep the last good snapshot, so that the gateway can start while the control
    plane is down. Without it, it cannot."""
    poll_seconds: Annotated[float, Field(ge=1, le=300)] = 10
    """How often to ask the control plane for a new snapshot."""
    redis_url: SecretStr | None = None
    """Where Redis is, as `redis://host:6379/0`, to share the counts of rate limits and budgets
    with other gateways, and to hear at once when the config changes, such as when a key is
    revoked. Without it, each gateway process counts by itself, `fail_closed` limits refuse
    everything, and changes arrive when the gateway next polls. Redis Cluster is not supported."""
    lease_grace_seconds: Annotated[float, Field(gt=0, le=3600)] = 60
    """How long after a request's total timeout its budget reservation and its place under a
    concurrency limit are given back, if the gateway that had it died."""
    internal_secret_file: Path | None = None
    """A file with the internal secrets that the control plane has, newest first. Without it,
    they are read from `TALLYGATE_INTERNAL_SECRET`."""
    pepper_file: Path | None = None
    """A file with the control plane's pepper, to check gateway keys. Without it, it is read
    from `TALLYGATE_PEPPER`."""
    trusted_proxies: Annotated[list[IPvAnyNetwork], NoDecode, BeforeValidator(comma_separated)] = []
    """Proxies in front of the gateway, such as `10.0.0.0/8, 192.168.0.0/16`. Only for a request
    from one of these is `X-Forwarded-For` read to find the client's address, which keys with
    an address allowlist are checked against. By default nobody is trusted."""
    kek_file: Path | None = None
    """A file with the key-encryption keys, newest first, to decrypt provider credentials.
    Without it, they are read from `TALLYGATE_KEK`."""
    host: str = "127.0.0.1"
    """The address to listen on."""
    port: PositiveInt = 8080
    """The port to listen on."""
    allow_private_upstreams: bool = False
    """Allow providers at private addresses, such as a model server in the same network. Link-local
    and cloud metadata addresses are refused either way."""
    max_request_bytes: PositiveInt = 32 * 1024 * 1024
    """The largest request body to accept. Larger ones get a 413 error."""
    max_connections: PositiveInt = 1000
    """The most connections to open to one provider. Each request in progress uses one."""
    retry_budget_percent: Annotated[float, Field(ge=0, le=100)] = 20
    """Retries and fallbacks of a route, as a share of its requests in the last 10 seconds, in
    each gateway process. More are refused, and the caller gets the last error."""
    retry_budget_per_second: Annotated[float, Field(ge=0)] = 10
    """Retries a second that a route may make whatever its traffic, so that a quiet route can
    still fall back."""
    breaker_failures: Annotated[int, Field(ge=1)] = 5
    """Failed attempts in a row that open a deployment's circuit breaker."""
    breaker_failure_rate: Annotated[float, Field(gt=0, le=1)] = 0.5
    """The share of failed attempts in the last 10 seconds that opens it."""
    breaker_min_attempts: Annotated[int, Field(ge=1)] = 20
    """The fewest attempts in the last 10 seconds for that share to count."""
    breaker_open_seconds: Annotated[float, Field(gt=0, le=3600)] = 30
    """How long an open breaker keeps requests away before it lets one through to try."""

    @property
    def breaker_rules(self) -> BreakerRules:
        return BreakerRules(
            consecutive_failures=self.breaker_failures,
            failure_rate=self.breaker_failure_rate,
            min_attempts=self.breaker_min_attempts,
            open_seconds=self.breaker_open_seconds,
        )

    @property
    def budget_rules(self) -> BudgetRules:
        return BudgetRules(
            percent=self.retry_budget_percent, min_per_second=self.retry_budget_per_second
        )

    @property
    def internal_secret(self) -> SecretSource:
        if self.internal_secret_file is not None:
            return SecretSource(file=str(self.internal_secret_file.absolute()))
        return SecretSource(env="TALLYGATE_INTERNAL_SECRET")

    @property
    def pepper(self) -> SecretSource:
        if self.pepper_file is not None:
            return SecretSource(file=str(self.pepper_file.absolute()))
        return SecretSource(env="TALLYGATE_PEPPER")

    @property
    def kek(self) -> SecretSource:
        if self.kek_file is not None:
            return SecretSource(file=str(self.kek_file.absolute()))
        return SecretSource(env="TALLYGATE_KEK")
