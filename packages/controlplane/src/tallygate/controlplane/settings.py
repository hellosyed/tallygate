"""Settings of the control plane, read from the environment."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Annotated

from pydantic import BeforeValidator, Field, IPvAnyNetwork, PositiveInt, SecretStr
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from tallygate.config.types import SecretSource, comma_separated
from tallygate.store.repositories import Delays

SIGN_IN_MEMORY = timedelta(days=1)
"""How long wrong passwords are counted after the last one."""


class ControlplaneSettings(BaseSettings):
    """The process that serves the admin API, started with `tallygate controlplane`."""

    model_config = SettingsConfigDict(
        env_prefix="TALLYGATE_CONTROLPLANE_", frozen=True, use_attribute_docstrings=True
    )

    database_url: SecretStr
    """Where Postgres is, as `postgresql+asyncpg://user:password@host:port/database`."""
    redis_url: SecretStr | None = None
    """Where Redis is, as `redis://host:6379/0`, to tell gateways at once when the config
    changes. Without it, they find out when they next poll."""
    host: str = "127.0.0.1"
    """The address to listen on."""
    port: PositiveInt = 8081
    """The port to listen on."""
    internal_host: str = "127.0.0.1"
    """The address of the internal API, which gateways fetch snapshots from. Gateways in other
    containers or machines need it on an address they can reach, such as `0.0.0.0`."""
    internal_port: PositiveInt = 8082
    """The port of the internal API."""
    internal_secret_file: Path | None = None
    """A file with the internal secrets, newest first, shared with every gateway. Without it,
    they are read from `TALLYGATE_INTERNAL_SECRET`."""
    pepper_file: Path | None = None
    """A file with the pepper. Without it, the pepper is read from `TALLYGATE_PEPPER`."""
    kek_file: Path | None = None
    """A file with the key-encryption keys, newest first. Without it, they are read from
    `TALLYGATE_KEK`."""
    session_hours: PositiveInt = 8
    """How long a session lasts at most."""
    session_idle_minutes: PositiveInt = 60
    """How long a session lasts without being used."""
    sign_in_free_attempts: PositiveInt = 5
    """Wrong passwords for one email from one address before each try has to wait. Accounts
    are never locked: the right password from another address still works."""
    sign_in_first_wait_seconds: Annotated[int, Field(ge=1, le=86_400)] = 1
    """The first wait. It doubles with each wrong password after that."""
    sign_in_longest_wait_minutes: Annotated[int, Field(ge=1, le=1_440)] = 15
    """The longest wait, at most a day. If it is shorter than the first wait, every wait is
    this long."""
    sign_in_address_free_attempts: PositiveInt = 100
    """Wrong passwords from one address, for any emails, before each try from it has to wait
    too. Higher, because many people can share an address."""
    allow_private_upstreams: bool = False
    """Allow saving providers at private addresses, such as a model server in the same network.
    Link-local and cloud metadata addresses are refused either way. The gateway has the same
    setting, `TALLYGATE_DATAPLANE_ALLOW_PRIVATE_UPSTREAMS`, and checks again when it connects."""
    trusted_proxies: Annotated[list[IPvAnyNetwork], NoDecode, BeforeValidator(comma_separated)] = []
    """Proxies in front of the control plane, such as `10.0.0.0/8, 192.168.0.0/16`. Only for a
    request from one of these is `X-Forwarded-For` read to find the client's address. By
    default nobody is trusted, and the address is the one the request came from."""
    key_rotation_hours: PositiveInt = 24
    """How long a rotated gateway key keeps working, unless the request says otherwise."""
    secure_cookies: bool = True
    """Send the session cookie over HTTPS only. Turn off only for a local test without TLS."""
    config_dir: Path | None = None
    """File mode: load the config from the YAML documents in this directory, and check it for
    changes. The admin API then only reads teams, projects, credentials, providers,
    deployments, routes, policies, rate limits and budgets. See ADR 0022."""
    config_poll_seconds: PositiveInt = 10
    """In file mode: how often to check the directory for changes."""
    config_prune: bool = False
    """In file mode: when a project is gone from the files, delete its gateway keys with it.
    Without this, such a load is refused, because a deleted key cannot be brought back."""

    @property
    def pepper(self) -> SecretSource:
        if self.pepper_file is not None:
            return SecretSource(file=str(self.pepper_file.absolute()))
        return SecretSource(env="TALLYGATE_PEPPER")

    @property
    def internal_secret(self) -> SecretSource:
        if self.internal_secret_file is not None:
            return SecretSource(file=str(self.internal_secret_file.absolute()))
        return SecretSource(env="TALLYGATE_INTERNAL_SECRET")

    @property
    def kek(self) -> SecretSource:
        if self.kek_file is not None:
            return SecretSource(file=str(self.kek_file.absolute()))
        return SecretSource(env="TALLYGATE_KEK")

    @property
    def session_lifetime(self) -> timedelta:
        return timedelta(hours=self.session_hours)

    @property
    def session_idle(self) -> timedelta:
        return timedelta(minutes=self.session_idle_minutes)

    def sign_in_delays(self, free: int) -> Delays:
        longest = timedelta(minutes=self.sign_in_longest_wait_minutes)
        return Delays(
            free=free,
            first=min(timedelta(seconds=self.sign_in_first_wait_seconds), longest),
            longest=longest,
            forget_after=SIGN_IN_MEMORY,
        )

    @property
    def key_rotation(self) -> timedelta:
        return timedelta(hours=self.key_rotation_hours)
