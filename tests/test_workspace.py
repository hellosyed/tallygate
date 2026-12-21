"""Checks on the shape of the workspace that no linter covers."""

from __future__ import annotations

import configparser
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
PACKAGES = sorted(path.parent for path in ROOT.glob("packages/*/pyproject.toml"))
PREFIX = "tallygate-"


def module_name(package: str) -> str:
    return "tallygate." + package.replace("-", "_")


def package_id(path: Path) -> str:
    return path.name


@pytest.fixture(scope="module")
def contracts() -> configparser.ConfigParser:
    parser = configparser.ConfigParser()
    parser.read(ROOT / ".importlinter")
    return parser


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


@pytest.mark.parametrize("package", PACKAGES, ids=package_id)
def test_import_contract_matches_declared_dependencies(
    package: Path, contracts: configparser.ConfigParser
) -> None:
    """What a package may import is exactly what its `pyproject.toml` declares."""
    project = tomllib.loads((package / "pyproject.toml").read_text())["project"]
    declared = {
        module_name(dependency.removeprefix(PREFIX))
        for dependency in project["dependencies"]
        if dependency.startswith(PREFIX)
    }
    everything = {module_name(path.name) for path in PACKAGES}
    contract = contracts[f"importlinter:contract:{package.name}"]
    forbidden = set(contract["forbidden_modules"].split())
    assert everything - forbidden - {module_name(package.name)} == declared


def test_mypy_sees_every_package() -> None:
    """A package missing from `mypy_path` fails to type-check once it is imported."""
    settings = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["mypy"]
    listed = {path.removeprefix("$MYPY_CONFIG_FILE_DIR/") for path in settings["mypy_path"]}
    assert listed == {f"packages/{path.name}/src" for path in PACKAGES}
