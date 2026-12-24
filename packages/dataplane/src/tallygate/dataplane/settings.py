"""Settings of the data plane, read from the environment."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Self

from pydantic import (
    AnyHttpUrl,
    BeforeValidator,
    Field,
    IPvAnyNetwork,
    PositiveInt,
    SecretStr,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from tallygate.config.types import SecretSource, comma_separated


class DataplaneSettings(BaseSettings):
    """The process that serves `/v1/*`, started with `tallygate dataplane`."""

    model_config = SettingsConfigDict(
        env_prefix="TALLYGATE_DATAPLANE_", frozen=True, use_attribute_docstrings=True
    )

    control_plane_url: AnyHttpUrl | None = None
    """The control plane's internal API, such as `http://controlplane:8082`, to get config
    snapshots from."""
    snapshot_file: Path | None = None
    """Where to keep the last good snapshot, so that the gateway can start while the control
    plane is down. Without it, it cannot."""
    poll_seconds: Annotated[float, Field(ge=1, le=300)] = 10
    """How often to ask the control plane for a new snapshot."""
    redis_url: SecretStr | None = None
    """Where Redis is, as `redis://host:6379/0`, to hear at once when the config changes, such
    as when a key is revoked. Without it, changes arrive when the gateway next polls."""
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
    config_file: Path | None = None
    """Temporary: a YAML file with the providers, deployments and routes to serve, read once at
    the start, instead of a control plane. Requests are not authenticated in this mode."""
    host: str = "127.0.0.1"
    """The address to listen on. With a YAML file there is no authentication, so only this
    machine can connect unless you change it."""
    port: PositiveInt = 8080
    """The port to listen on."""
    allow_private_upstreams: bool = False
    """Allow providers at private addresses, such as a model server in the same network. Link-local
    and cloud metadata addresses are refused either way."""
    max_request_bytes: PositiveInt = 32 * 1024 * 1024
    """The largest request body to accept. Larger ones get a 413 error."""
    max_connections: PositiveInt = 1000
    """The most connections to open to one provider. Each request in progress uses one."""

    @model_validator(mode="after")
    def _one_source(self) -> Self:
        if (self.control_plane_url is None) == (self.config_file is None):
            raise ValueError("set either control_plane_url or config_file")
        return self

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
