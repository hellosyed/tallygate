"""Settings of the control plane, read from the environment."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from pydantic import PositiveInt, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from tallygate.config.types import SecretSource


class ControlplaneSettings(BaseSettings):
    """The process that serves the admin API, started with `tallygate controlplane`."""

    model_config = SettingsConfigDict(
        env_prefix="TALLYGATE_CONTROLPLANE_", frozen=True, use_attribute_docstrings=True
    )

    database_url: SecretStr
    """Where Postgres is, as `postgresql+asyncpg://user:password@host:port/database`."""
    host: str = "127.0.0.1"
    """The address to listen on."""
    port: PositiveInt = 8081
    """The port to listen on."""
    pepper_file: Path | None = None
    """A file with the pepper. Without it, the pepper is read from `TALLYGATE_PEPPER`."""
    kek_file: Path | None = None
    """A file with the key-encryption keys, newest first. Without it, they are read from
    `TALLYGATE_KEK`."""
    session_hours: PositiveInt = 8
    """How long a session lasts at most."""
    session_idle_minutes: PositiveInt = 60
    """How long a session lasts without being used."""
    lock_after: PositiveInt = 5
    """Wrong passwords in a row that lock an account."""
    lock_minutes: PositiveInt = 15
    """How long a locked account stays locked."""
    key_rotation_hours: PositiveInt = 24
    """How long a rotated gateway key keeps working, unless the request says otherwise."""
    secure_cookies: bool = True
    """Send the session cookie over HTTPS only. Turn off only for a local test without TLS."""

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

    @property
    def session_lifetime(self) -> timedelta:
        return timedelta(hours=self.session_hours)

    @property
    def session_idle(self) -> timedelta:
        return timedelta(minutes=self.session_idle_minutes)

    @property
    def lock_for(self) -> timedelta:
        return timedelta(minutes=self.lock_minutes)

    @property
    def key_rotation(self) -> timedelta:
        return timedelta(hours=self.key_rotation_hours)
