"""Snapshots made from config documents, for gateways that run without a control plane.

Tests, the benchmark and `just dev` serve the example YAML this way. Gateway keys have no
config document, so each snapshot gets keys made here. Only for tests and trying things out.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import yaml
from pydantic import SecretStr

from tallygate.config import crypto, tokens
from tallygate.config.documents import (
    Budget,
    BudgetSpec,
    Credential,
    Deployment,
    DeploymentSpec,
    Policy,
    PolicySpec,
    Provider,
    ProviderSpec,
    RateLimit,
    RateLimitSpec,
    Route,
    RouteSpec,
    parse_document,
)
from tallygate.config.signing import InternalSecrets, generate_internal_secret
from tallygate.config.snapshot import (
    Entry,
    Snapshot,
    SnapshotConfig,
    SnapshotCredential,
    SnapshotKey,
    in_order,
    to_file,
)
from tallygate.config.types import read_secret

if TYPE_CHECKING:
    from pathlib import Path

    from starlette.types import ASGIApp, Receive, Scope, Send

ORG = uuid.UUID("01900000-0000-7000-8000-00000000000a")
ALL_SCOPES = ("chat", "embeddings", "models:read")


def _id(kind: str, name: str) -> uuid.UUID:
    # Stable, so that the same documents make the same snapshot.
    return uuid.uuid5(ORG, f"{kind}/{name}")


@dataclass(frozen=True)
class Secrets:
    """What a gateway needs to read the snapshot: the same values a control plane would have."""

    internal: str = field(default_factory=generate_internal_secret, repr=False)
    kek: str = field(default_factory=crypto.generate_key, repr=False)
    pepper: str = field(default_factory=tokens.generate_pepper, repr=False)

    @property
    def environment(self) -> dict[str, str]:
        return {
            "TALLYGATE_INTERNAL_SECRET": self.internal,
            "TALLYGATE_KEK": self.kek,
            "TALLYGATE_PEPPER": self.pepper,
        }

    @property
    def keyring(self) -> crypto.Keyring:
        return crypto.Keyring.parse(self.kek)

    @property
    def peppered(self) -> tokens.Pepper:
        return tokens.Pepper.parse(self.pepper)

    @property
    def signing(self) -> InternalSecrets:
        return InternalSecrets.parse(self.internal)


def snapshot_of(
    text: str, secrets: Secrets, keys: tuple[tokens.Issued, ...], version: int = 1
) -> Snapshot:
    """A snapshot of the documents in `text`, with `keys` allowed to use every route."""
    credentials: list[SnapshotCredential] = []
    providers: list[Entry[ProviderSpec]] = []
    deployments: list[Entry[DeploymentSpec]] = []
    routes: list[Entry[RouteSpec]] = []
    policies: list[Entry[PolicySpec]] = []
    rate_limits: list[Entry[RateLimitSpec]] = []
    budgets: list[Entry[BudgetSpec]] = []
    for raw in yaml.safe_load_all(text):
        if raw is None:
            continue
        document = parse_document(raw)
        name = document.metadata.name
        identity = _id(document.kind, name)
        if isinstance(document, Credential):
            secret = SecretStr(read_secret(document.spec.value_from))
            sealed = crypto.seal(
                secret, org_id=ORG, credential_id=identity, keyring=secrets.keyring
            )
            credentials.append(
                SnapshotCredential(
                    id=identity,
                    name=name,
                    kek_id=sealed.kek_id,
                    wrapped_dek=sealed.wrapped_dek.hex(),
                    ciphertext=sealed.ciphertext.hex(),
                )
            )
        elif isinstance(document, Provider):
            providers.append(Entry(id=identity, name=name, spec=document.spec))
        elif isinstance(document, Deployment):
            deployments.append(Entry(id=identity, name=name, spec=document.spec))
        elif isinstance(document, Route):
            routes.append(Entry(id=identity, name=name, spec=document.spec))
        elif isinstance(document, Policy):
            policies.append(Entry(id=identity, name=name, spec=document.spec))
        elif isinstance(document, RateLimit):
            rate_limits.append(Entry(id=identity, name=name, spec=document.spec))
        elif isinstance(document, Budget):
            budgets.append(Entry(id=identity, name=name, spec=document.spec))
    config = SnapshotConfig(
        org=ORG,
        keys=in_order(_key(issued, secrets) for issued in keys),
        credentials=in_order(credentials),
        providers=in_order(providers),
        deployments=in_order(deployments),
        routes=in_order(routes),
        policies=in_order(policies),
        rate_limits=in_order(rate_limits),
        budgets=in_order(budgets),
    )
    return Snapshot.of(config, version)


def _key(issued: tokens.Issued, secrets: Secrets) -> SnapshotKey:
    return SnapshotKey(
        id=_id("Key", issued.prefix),
        prefix=issued.prefix,
        secret_hmac=secrets.peppered.digest("gateway key", issued.secret).hex(),
        team="default",
        project="default",
        scopes=ALL_SCOPES,
        allowed_routes=(),
        ip_allowlist=(),
        expires_at=None,
        lineage=(issued.prefix,),
    )


def write_snapshot(path: Path, snapshot: Snapshot, secrets: Secrets) -> None:
    """Write the snapshot as a gateway keeps it, so that a gateway can start from it."""
    data = snapshot.canonical()
    path.write_bytes(to_file(data, secrets.signing.sign(data)))
    path.chmod(0o600)


def sending(key: tokens.Issued, app: ASGIApp) -> ASGIApp:
    """Adds `key` to each request that has no `Authorization` of its own, for clients that were
    written before gateways checked keys. The gateway still checks it."""
    header = (b"authorization", f"Bearer {key.text}".encode())

    async def keyed(scope: Scope, receive: Receive, send: Send) -> None:
        headers = scope.get("headers", [])
        if scope["type"] == "http" and not any(name == b"authorization" for name, _ in headers):
            scope = {**scope, "headers": [*headers, header]}
        await app(scope, receive, send)

    return keyed
