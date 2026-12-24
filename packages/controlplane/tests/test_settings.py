"""Settings of the control plane, from the environment."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from tallygate.config.types import SecretSource
from tallygate.controlplane.settings import ControlplaneSettings

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def test_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TALLYGATE_CONTROLPLANE_DATABASE_URL", "postgresql+asyncpg://db/tallygate")
    settings = ControlplaneSettings()
    assert settings.pepper == SecretSource(env="TALLYGATE_PEPPER")
    assert settings.kek == SecretSource(env="TALLYGATE_KEK")
    assert (settings.session_lifetime, settings.session_idle) == (
        timedelta(hours=8),
        timedelta(hours=1),
    )
    assert (settings.sign_in_free_attempts, settings.sign_in_address_free_attempts) == (5, 100)
    delays = settings.sign_in_delays(5)
    assert (delays.first, delays.longest) == (timedelta(seconds=1), timedelta(minutes=15))
    assert settings.trusted_proxies == []
    assert settings.key_rotation == timedelta(hours=24)
    assert settings.port == 8081
    assert "tallygate" not in repr(settings.database_url)


def test_secrets_from_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TALLYGATE_CONTROLPLANE_DATABASE_URL", "postgresql+asyncpg://db/tallygate")
    monkeypatch.setenv("TALLYGATE_CONTROLPLANE_PEPPER_FILE", str(tmp_path / "pepper"))
    monkeypatch.setenv("TALLYGATE_CONTROLPLANE_KEK_FILE", str(tmp_path / "kek"))
    settings = ControlplaneSettings()
    assert settings.pepper == SecretSource(file=str(tmp_path / "pepper"))
    assert settings.kek == SecretSource(file=str(tmp_path / "kek"))
