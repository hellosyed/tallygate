"""Checks on the shape of the workspace that no linter covers."""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
PACKAGES = sorted(path.parent for path in ROOT.glob("packages/*/pyproject.toml"))


def package_id(path: Path) -> str:
    return path.name


def test_every_package_is_found() -> None:
    assert len(PACKAGES) == 17


def test_namespace_has_no_init_module() -> None:
    """A single `tallygate/__init__.py` would hide every other package."""
    assert list(ROOT.glob("packages/*/src/tallygate/__init__.py")) == []


@pytest.mark.parametrize("package", PACKAGES, ids=package_id)
def test_package_is_typed_and_documented(package: Path) -> None:
    source = package / "src" / "tallygate" / package.name.replace("-", "_")
    assert (source / "__init__.py").is_file()
    assert (source / "py.typed").is_file()
    assert (package / "README.md").is_file()
