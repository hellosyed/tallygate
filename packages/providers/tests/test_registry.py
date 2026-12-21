"""Adapters are found through entry points, so that other packages can add some."""

from __future__ import annotations

from importlib.metadata import EntryPoint, EntryPoints

import pytest

from tallygate.providers import registry
from tallygate.providers.adapter import ProviderAdapter
from tallygate.providers.registry import UnknownProviderError, adapter_type

INSTALLED = {
    "theirs": "tallygate.providers.adapter:ProviderAdapter",
    "broken": "tallygate.providers.registry:GROUP",
}


@pytest.fixture(autouse=True)
def installed(monkeypatch: pytest.MonkeyPatch) -> None:
    def entry_points(*, group: str) -> EntryPoints:
        return EntryPoints(EntryPoint(name, value, group) for name, value in INSTALLED.items())

    monkeypatch.setattr(registry, "entry_points", entry_points)


def test_an_installed_adapter_is_found() -> None:
    assert adapter_type("theirs") is ProviderAdapter


def test_an_unknown_type_names_the_known_ones() -> None:
    with pytest.raises(UnknownProviderError, match="broken, theirs"):
        adapter_type("mine")


def test_anything_else_is_refused() -> None:
    with pytest.raises(TypeError, match="broken"):
        adapter_type("broken")
