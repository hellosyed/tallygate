"""Starting the data plane from the command line."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from tallygate.dataplane.command import dataplane
from tallygate.dataplane.settings import DataplaneSettings
from tallygate.providers.offload import INLINE_BYTES, offload

EXAMPLE = Path(__file__).parents[3] / "examples" / "config" / "local.yaml"


def test_a_wrong_setting_is_named(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("TALLYGATE_DATAPLANE_CONFIG_FILE", raising=False)
    monkeypatch.setenv("TALLYGATE_DATAPLANE_PORT", "zero")
    with pytest.raises(SystemExit) as caught:
        dataplane()
    assert caught.value.code == 2
    problems = capsys.readouterr().err.splitlines()
    assert [line.split(":")[0] for line in problems] == ["TALLYGATE_DATAPLANE_PORT"]


@pytest.mark.parametrize("both", [False, True])
def test_one_source_of_config(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], both: bool
) -> None:
    monkeypatch.delenv("TALLYGATE_DATAPLANE_CONFIG_FILE", raising=False)
    monkeypatch.delenv("TALLYGATE_DATAPLANE_CONTROL_PLANE_URL", raising=False)
    if both:
        monkeypatch.setenv("TALLYGATE_DATAPLANE_CONFIG_FILE", str(EXAMPLE))
        monkeypatch.setenv("TALLYGATE_DATAPLANE_CONTROL_PLANE_URL", "http://controlplane:8082")
    with pytest.raises(SystemExit) as caught:
        dataplane()
    assert caught.value.code == 2
    assert "set either control_plane_url or config_file" in capsys.readouterr().err


def test_secrets_are_needed_for_snapshots(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("TALLYGATE_DATAPLANE_CONFIG_FILE", raising=False)
    monkeypatch.setenv("TALLYGATE_DATAPLANE_CONTROL_PLANE_URL", "http://controlplane:8082")
    monkeypatch.delenv("TALLYGATE_INTERNAL_SECRET", raising=False)
    with pytest.raises(SystemExit) as caught:
        dataplane()
    assert caught.value.code == 2
    assert "TALLYGATE_INTERNAL_SECRET" in capsys.readouterr().err


def test_a_wrong_file_is_an_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("TALLYGATE_DATAPLANE_CONFIG_FILE", str(tmp_path / "none.yaml"))
    with pytest.raises(SystemExit) as caught:
        dataplane()
    assert caught.value.code == 2
    assert "none.yaml" in capsys.readouterr().err


def test_the_defaults_are_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TALLYGATE_DATAPLANE_CONFIG_FILE", str(EXAMPLE))
    settings = DataplaneSettings()
    assert settings.host == "127.0.0.1"
    assert not settings.allow_private_upstreams


@pytest.mark.anyio
@pytest.mark.parametrize(("size", "same_thread"), [(INLINE_BYTES, True), (INLINE_BYTES + 1, False)])
async def test_only_large_work_goes_to_a_thread(size: int, same_thread: bool) -> None:
    here = threading.get_ident()
    assert (await offload(threading.get_ident, size=size) == here) is same_thread


@pytest.mark.parametrize("text", ["10.0.0.0/8, 2001:db8::/32", '["10.0.0.0/8", "2001:db8::/32"]'])
def test_trusted_proxies_from_the_environment(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setenv("TALLYGATE_DATAPLANE_CONFIG_FILE", str(EXAMPLE))
    monkeypatch.setenv("TALLYGATE_DATAPLANE_TRUSTED_PROXIES", text)
    found = DataplaneSettings().trusted_proxies
    assert [str(network) for network in found] == ["10.0.0.0/8", "2001:db8::/32"]
