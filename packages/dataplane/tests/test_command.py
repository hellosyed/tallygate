"""Starting the data plane from the command line."""

from __future__ import annotations

import threading

import pytest

from tallygate.dataplane.command import dataplane
from tallygate.dataplane.settings import DataplaneSettings
from tallygate.providers.offload import INLINE_BYTES, offload
from tallygate.testing.snapshots import Secrets

CONTROL_PLANE = "http://controlplane:8082"


def test_a_wrong_setting_is_named(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("TALLYGATE_DATAPLANE_CONTROL_PLANE_URL", raising=False)
    monkeypatch.setenv("TALLYGATE_DATAPLANE_PORT", "zero")
    with pytest.raises(SystemExit) as caught:
        dataplane()
    assert caught.value.code == 2
    problems = capsys.readouterr().err.splitlines()
    assert [line.split(":")[0] for line in problems] == [
        "TALLYGATE_DATAPLANE_CONTROL_PLANE_URL",
        "TALLYGATE_DATAPLANE_PORT",
    ]


@pytest.mark.parametrize(
    "missing", ["TALLYGATE_INTERNAL_SECRET", "TALLYGATE_KEK", "TALLYGATE_PEPPER"]
)
def test_secrets_are_needed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], missing: str
) -> None:
    for name, value in Secrets().environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv(missing)
    monkeypatch.setenv("TALLYGATE_DATAPLANE_CONTROL_PLANE_URL", CONTROL_PLANE)
    with pytest.raises(SystemExit) as caught:
        dataplane()
    assert caught.value.code == 2
    assert missing in capsys.readouterr().err


def test_the_defaults_are_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TALLYGATE_DATAPLANE_CONTROL_PLANE_URL", CONTROL_PLANE)
    settings = DataplaneSettings()
    assert settings.host == "127.0.0.1"
    assert not settings.allow_private_upstreams
    assert settings.trusted_proxies == []
    assert settings.poll_seconds == 10


@pytest.mark.anyio
@pytest.mark.parametrize(("size", "same_thread"), [(INLINE_BYTES, True), (INLINE_BYTES + 1, False)])
async def test_only_large_work_goes_to_a_thread(size: int, same_thread: bool) -> None:
    here = threading.get_ident()
    assert (await offload(threading.get_ident, size=size) == here) is same_thread


@pytest.mark.parametrize("text", ["10.0.0.0/8, 2001:db8::/32", '["10.0.0.0/8", "2001:db8::/32"]'])
def test_trusted_proxies_from_the_environment(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setenv("TALLYGATE_DATAPLANE_CONTROL_PLANE_URL", CONTROL_PLANE)
    monkeypatch.setenv("TALLYGATE_DATAPLANE_TRUSTED_PROXIES", text)
    found = DataplaneSettings().trusted_proxies
    assert [str(network) for network in found] == ["10.0.0.0/8", "2001:db8::/32"]
