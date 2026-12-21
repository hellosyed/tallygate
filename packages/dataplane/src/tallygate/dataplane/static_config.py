"""Temporary: routes from one YAML file, until the control plane sends snapshots.

This whole module goes away then, so nothing else may depend on how it reads its file. It
refuses everything it would otherwise have to ignore, because a budget that is silently not
enforced is worse than none.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, override

import yaml
from pydantic import ValidationError

from tallygate.config.documents import (
    Capability,
    Credential,
    Deployment,
    Provider,
    Route,
    parse_document,
)
from tallygate.providers.http import Timeouts

if TYPE_CHECKING:
    from collections.abc import Hashable, Mapping
    from datetime import datetime

    from tallygate.config.types import SecretSource
    from tallygate.core.clock import Clock

type _Supported = Credential | Provider | Deployment | Route

_OPENAI_URL = "https://api.openai.com/v1"
_OPENAI_FORMAT = {"openai", "openai_compatible", "fake"}


class ConfigError(Exception):
    """The file cannot be used. The message says what to change and holds no secret."""


@dataclass(frozen=True, slots=True)
class Upstream:
    """One provider account."""

    name: str
    base_url: str
    headers: Mapping[str, str] = field(repr=False)


@dataclass(frozen=True, slots=True)
class Target:
    """Where requests for one model alias go."""

    upstream: Upstream
    model: str
    capabilities: frozenset[Capability]
    timeouts: Timeouts


@dataclass(frozen=True, slots=True)
class StaticConfig:
    targets: Mapping[str, Target]
    """By model alias."""
    loaded_at: datetime


def load_config(path: Path, clock: Clock) -> StaticConfig:
    try:
        text = path.read_text()
    except OSError as error:
        raise ConfigError(f"cannot read {path}: {error.strerror}") from error
    return read_config(text, clock)


def read_config(text: str, clock: Clock) -> StaticConfig:
    documents = _documents(text)
    targets = {
        name: _target(route, documents)
        for (kind, name), route in documents.items()
        if kind == "Route" and isinstance(route, Route) and route.spec.enabled
    }
    if not targets:
        raise ConfigError("the file has no enabled Route, so there is nothing to serve")
    return StaticConfig(targets, clock.now())


def _documents(text: str) -> dict[tuple[str, str], _Supported]:
    found: dict[tuple[str, str], _Supported] = {}
    try:
        raw_documents = [raw for raw in yaml.load_all(text, _UniqueKeyLoader) if raw is not None]
    except yaml.YAMLError as error:
        raise ConfigError(f"the file is not valid YAML: {error}") from error
    for number, raw in enumerate(raw_documents, start=1):
        try:
            document = parse_document(raw)
        except ValidationError as error:
            problems = "; ".join(
                f"{'.'.join(map(str, problem['loc']))}: {problem['msg']}"
                for problem in error.errors(include_input=False, include_url=False)
            )
            raise ConfigError(f"document {number}: {problems}") from None
        where = f"{document.kind} {document.metadata.name}"
        if not isinstance(document, (Credential, Provider, Deployment, Route)):
            raise ConfigError(f"{where}: a {document.kind} has no effect yet; remove it")
        key = (document.kind, document.metadata.name)
        if key in found:
            raise ConfigError(f"{where} is defined twice")
        found[key] = document
    return found


def _find[Kind: _Supported](
    documents: Mapping[tuple[str, str], _Supported], kind: type[Kind], name: str, used_by: str
) -> Kind:
    document = documents.get((kind.__name__, name))
    if not isinstance(document, kind):
        raise ConfigError(f"{used_by} mentions {kind.__name__} {name}, which does not exist")
    return document


def _target(route: Route, documents: Mapping[tuple[str, str], _Supported]) -> Target:
    where = f"Route {route.metadata.name}"
    if route.spec.strategy != "priority":
        raise ConfigError(f"{where}: only the priority strategy works so far")
    if route.spec.cache.enabled:
        raise ConfigError(f"{where}: there is no cache yet")
    for target in sorted(route.spec.targets, key=lambda target: target.priority):
        deployment = _find(documents, Deployment, target.deployment, where)
        if deployment.spec.enabled:
            break
    else:
        raise ConfigError(f"{where}: every deployment is disabled")
    timeouts = route.spec.timeouts
    return Target(
        upstream=_upstream(deployment, documents),
        model=deployment.spec.upstream_model,
        capabilities=frozenset(deployment.spec.capabilities),
        timeouts=Timeouts(
            connect=timeouts.connect_ms / 1000,
            first_byte=timeouts.first_byte_ms / 1000,
            idle=timeouts.idle_ms / 1000,
            total=timeouts.total_ms / 1000,
        ),
    )


def _upstream(deployment: Deployment, documents: Mapping[tuple[str, str], _Supported]) -> Upstream:
    provider = _find(
        documents, Provider, deployment.spec.provider, f"Deployment {deployment.metadata.name}"
    )
    where = f"Provider {provider.metadata.name}"
    if provider.spec.type not in _OPENAI_FORMAT:
        raise ConfigError(f"{where}: type {provider.spec.type} is not supported yet")
    base_url = provider.spec.base_url or (_OPENAI_URL if provider.spec.type == "openai" else None)
    if base_url is None:
        raise ConfigError(f"{where}: needs a baseUrl")
    headers = dict(provider.spec.settings.extra_headers)
    if provider.spec.settings.organization is not None:
        headers["OpenAI-Organization"] = provider.spec.settings.organization
    if provider.spec.credential is not None:
        credential = _find(documents, Credential, provider.spec.credential, where)
        secret = _secret(credential.spec.value_from, f"Credential {credential.metadata.name}")
        headers["Authorization"] = f"Bearer {secret}"
    return Upstream(provider.metadata.name, base_url.rstrip("/"), headers)


def _secret(source: SecretSource, where: str) -> str:
    if source.env is not None:
        value = os.environ.get(source.env, "")
        place = f"environment variable {source.env}"
    else:
        path = Path(source.file or "")
        place = f"file {path}"
        try:
            value = path.read_text().removesuffix("\n")
        except (OSError, UnicodeDecodeError) as error:
            raise ConfigError(f"{where}: cannot read {place}") from error
    if not value:
        raise ConfigError(f"{where}: {place} is not set or empty")
    if not re.fullmatch(r"[\x21-\x7e]+", value):
        raise ConfigError(f"{where}: {place} has characters that cannot be in an API key")
    return value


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
