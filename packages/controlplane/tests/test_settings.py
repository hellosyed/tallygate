"""Settings of the control plane, from the environment."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from tallygate.config.types import SecretSource
from tallygate.controlplane.settings import ControlplaneSettings

if TYPE_CHECKING:
    from pathlib import Path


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


@pytest.mark.parametrize(
    ("first", "longest", "expected"),
    [("86400", "1440", (86_400, 86_400)), ("3600", "1", (60, 60)), ("1", "15", (1, 900))],
)
def test_sign_in_waits_never_get_too_long(
    monkeypatch: pytest.MonkeyPatch, first: str, longest: str, expected: tuple[int, int]
) -> None:
    monkeypatch.setenv("TALLYGATE_CONTROLPLANE_DATABASE_URL", "postgresql+asyncpg://db/tallygate")
    monkeypatch.setenv("TALLYGATE_CONTROLPLANE_SIGN_IN_FIRST_WAIT_SECONDS", first)
    monkeypatch.setenv("TALLYGATE_CONTROLPLANE_SIGN_IN_LONGEST_WAIT_MINUTES", longest)
    delays = ControlplaneSettings().sign_in_delays(5)
    assert (delays.first.total_seconds(), delays.longest.total_seconds()) == expected


@pytest.mark.parametrize(
    ("name", "value"),
    [("SIGN_IN_FIRST_WAIT_SECONDS", "86401"), ("SIGN_IN_LONGEST_WAIT_MINUTES", "1441")],
)
def test_sign_in_waits_have_a_ceiling(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv("TALLYGATE_CONTROLPLANE_DATABASE_URL", "postgresql+asyncpg://db/tallygate")
    monkeypatch.setenv(f"TALLYGATE_CONTROLPLANE_{name}", value)
    with pytest.raises(ValidationError):
        ControlplaneSettings()


def test_secrets_from_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("TALLYGATE_CONTROLPLANE_DATABASE_URL", "postgresql+asyncpg://db/tallygate")
    monkeypatch.setenv("TALLYGATE_CONTROLPLANE_PEPPER_FILE", str(tmp_path / "pepper"))
    monkeypatch.setenv("TALLYGATE_CONTROLPLANE_KEK_FILE", str(tmp_path / "kek"))
    settings = ControlplaneSettings()
    assert settings.pepper == SecretSource(file=str(tmp_path / "pepper"))
    assert settings.kek == SecretSource(file=str(tmp_path / "kek"))


@pytest.mark.parametrize(
    ("text", "networks"),
    [
        ("", []),
        ("10.0.0.0/8", ["10.0.0.0/8"]),
        ("10.0.0.0/8, 2001:db8::/32", ["10.0.0.0/8", "2001:db8::/32"]),
        ('["10.0.0.0/8"]', ["10.0.0.0/8"]),
    ],
)
def test_trusted_proxies_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, text: str, networks: list[str]
) -> None:
    monkeypatch.setenv("TALLYGATE_CONTROLPLANE_DATABASE_URL", "postgresql+asyncpg://db/x")
    monkeypatch.setenv("TALLYGATE_CONTROLPLANE_TRUSTED_PROXIES", text)
    found = ControlplaneSettings().trusted_proxies
    assert [str(network) for network in found] == networks
