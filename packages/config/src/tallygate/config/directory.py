"""Reading a directory of config documents, for file mode (ADR 0022).

Every `.yaml` and `.yml` file under the directory is read once, in order of path. The documents
and the fingerprint come from the same bytes, so a file that is replaced during a read cannot be
half seen. Hidden names are skipped: Kubernetes mounts a ConfigMap through `..data` directories.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, override

import yaml
from pydantic import SecretStr, ValidationError

from tallygate.config.documents import (
    AnyDocument,
    Budget,
    Credential,
    Deployment,
    Policy,
    Project,
    Provider,
    RateLimit,
    Route,
    parse_document,
)
from tallygate.config.types import UnreadableSecretError, read_secret

if TYPE_CHECKING:
    from collections.abc import Hashable, Iterator, Mapping
    from pathlib import Path

    from tallygate.config.types import Scope

SUFFIXES = frozenset({".yaml", ".yml"})


class ConfigFilesError(ValueError):
    """The files cannot be loaded. The message names the file and document, and holds no secret."""


@dataclass(frozen=True)
class Placed:
    """A document and where it is: `teams.yaml, document 2`."""

    document: AnyDocument
    where: str


@dataclass(frozen=True)
class ConfigFiles:
    documents: tuple[Placed, ...]
    secrets: Mapping[str, SecretStr] = field(repr=False)
    """Each credential's secret, by the credential's name."""
    fingerprint: str
    """A SHA-256 of every file read and every secret, to tell when anything changed."""


class _UniqueKeyLoader(yaml.SafeLoader):
    """PyYAML keeps the last of two equal keys without a word."""

    @override
    def construct_mapping(
        self, node: yaml.MappingNode, deep: bool = False
    ) -> dict[Hashable, object]:
        keys = [
            self.construct_object(key, deep=True)
            for key, _ in node.value
            if key.tag != "tag:yaml.org,2002:merge"
        ]
        for index, key in enumerate(keys):
            if key in keys[:index]:
                raise yaml.constructor.ConstructorError(
                    None, None, f"the key {key!r} is there twice", node.start_mark
                )
        return super().construct_mapping(node, deep)


def _files(directory: Path) -> Iterator[Path]:
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory)
        if any(part.startswith(".") for part in relative.parts):
            continue
        if path.suffix in SUFFIXES and path.is_file():
            yield path


def _problems(error: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in problem['loc']) or 'document'}: {problem['msg']}"
        for problem in error.errors(include_url=False, include_input=False)
    )


def _documents(relative: str, data: bytes) -> Iterator[Placed]:
    try:
        raw = list(yaml.load_all(data, Loader=_UniqueKeyLoader))
    except yaml.YAMLError as error:
        raise ConfigFilesError(f"{relative}: {error}") from None
    for number, document in enumerate(raw, start=1):
        if document is None:
            continue
        where = f"{relative}, document {number}"
        try:
            yield Placed(parse_document(document), where)
        except ValidationError as error:
            raise ConfigFilesError(f"{where}: {_problems(error)}") from None


def _secret(placed: Placed, credential: Credential) -> SecretStr:
    try:
        text = read_secret(credential.spec.value_from)
    except UnreadableSecretError as error:
        raise ConfigFilesError(
            f"{placed.where}: credential {credential.metadata.name}: {error}"
        ) from None
    return SecretStr(text.removesuffix("\n").removesuffix("\r"))


def _scope_names(scope: Scope) -> Iterator[tuple[str, str]]:
    if scope.team is not None:
        yield "Team", scope.team
    if scope.project is not None:
        yield "Project", scope.project
    if scope.route is not None:
        yield "Route", scope.route


def _references(document: AnyDocument) -> Iterator[tuple[str, str]]:
    """The documents it names, as (kind, name). A key in a scope is in the store, not the files."""
    match document:
        case Project():
            yield "Team", document.spec.team
        case Provider() if document.spec.credential is not None:
            yield "Credential", document.spec.credential
        case Deployment():
            yield "Provider", document.spec.provider
        case Route():
            for target in document.spec.targets:
                yield "Deployment", target.deployment
        case RateLimit():
            yield from _scope_names(document.spec.scope)
            if document.spec.route is not None:
                yield "Route", document.spec.route
        case Budget():
            yield from _scope_names(document.spec.scope)
        case Policy():
            for binding in document.spec.bindings:
                yield from _scope_names(binding.scope)
        case _:
            pass


def read_config_files(directory: Path) -> ConfigFiles:
    """Read and check every document under `directory`, and the credentials' secrets.

    Raises `ConfigFilesError` for a directory that is missing or has no documents, since
    loading it would delete the whole config.
    """
    if not directory.is_dir():
        raise ConfigFilesError(f"the config directory {directory} does not exist")
    digest = hashlib.sha256()
    documents: list[Placed] = []
    for path in _files(directory):
        relative = path.relative_to(directory).as_posix()
        try:
            data = path.read_bytes()
        except OSError as error:
            raise ConfigFilesError(f"{relative}: cannot read it: {error.strerror}") from None
        digest.update(f"{relative}\0{len(data)}\0".encode())
        digest.update(data)
        documents.extend(_documents(relative, data))
    if not documents:
        raise ConfigFilesError(f"the config directory {directory} has no documents")
    seen: dict[tuple[str, str], str] = {}
    for placed in documents:
        key = (placed.document.kind, placed.document.metadata.name)
        if key in seen:
            raise ConfigFilesError(
                f"{placed.where}: the {key[0]} {key[1]!r} is also in {seen[key]}"
            )
        seen[key] = placed.where
    for placed in documents:
        for kind, name in _references(placed.document):
            if (kind, name) not in seen:
                raise ConfigFilesError(
                    f"{placed.where}: names the {kind} {name!r}, which no file has"
                )
    secrets: dict[str, SecretStr] = {}
    for placed in documents:
        if isinstance(placed.document, Credential):
            secret = _secret(placed, placed.document)
            secrets[placed.document.metadata.name] = secret
            value = secret.get_secret_value().encode()
            digest.update(f"\0secret\0{placed.document.metadata.name}\0{len(value)}\0".encode())
            digest.update(value)
    return ConfigFiles(tuple(documents), secrets, digest.hexdigest())
