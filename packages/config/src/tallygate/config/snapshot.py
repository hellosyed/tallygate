"""The config that the gateway serves from, compiled by the control plane (ADR 0021).

The same config always gives the same bytes: lists are in order of id, fields in order of
name, and nothing records when it was compiled. Its SHA-256 is then its identity.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Annotated, Final, Literal, Protocol
from uuid import UUID

from pydantic import (
    AwareDatetime,
    ConfigDict,
    Field,
    IPvAnyNetwork,
    PositiveInt,
    ValidationError,
    model_validator,
)

from tallygate.config.documents import (
    BudgetSpec,
    DeploymentSpec,
    PolicySpec,
    ProviderSpec,
    RateLimitSpec,
    RouteSpec,
)
from tallygate.config.signing import SigningError
from tallygate.config.tokens import PREFIX_LENGTH
from tallygate.config.types import ConfigModel, Name

if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Self

    from tallygate.config.signing import InternalSecrets

FORMAT: Final = 1
"""Raised whenever a gateway could misread a snapshot made for another format."""

type Prefix = Annotated[str, Field(pattern=rf"^[A-Za-z0-9]{{{PREFIX_LENGTH}}}$")]
type Hex = Annotated[str, Field(pattern=r"^([0-9a-f]{2})+$")]
type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class SnapshotModel(ConfigModel):
    """Read from JSON by the gateway, and made in Python by the control plane."""

    model_config = ConfigDict(validate_by_name=True, validate_by_alias=True)


class SnapshotKey(SnapshotModel):
    """A gateway key that is not revoked."""

    id: UUID
    prefix: Prefix
    secret_hmac: Digest
    """The HMAC of the secret, keyed with the pepper, in hex."""
    team: Name
    project: Name
    scopes: tuple[str, ...]
    allowed_routes: tuple[str, ...]
    """Empty for every route."""
    ip_allowlist: tuple[IPvAnyNetwork, ...]
    """Empty for anywhere."""
    expires_at: AwareDatetime | None
    """Judged by the gateway, so that the snapshot does not change when a key expires."""
    lineage: tuple[Prefix, ...]
    """This key's prefix, then the keys it was rotated from, newest first. A limit on any of
    them applies to this key too (ADR 0019)."""


class SnapshotCredential(SnapshotModel):
    """A provider credential, encrypted as it is stored (ADR 0017)."""

    id: UUID
    name: Name
    kek_id: str
    wrapped_dek: Hex
    ciphertext: Hex


class Entry[Spec: ConfigModel](SnapshotModel):
    id: UUID
    name: Name
    spec: Spec


class SnapshotConfig(SnapshotModel):
    """Everything about one organisation that the gateway needs."""

    org: UUID
    keys: tuple[SnapshotKey, ...]
    credentials: tuple[SnapshotCredential, ...]
    providers: tuple[Entry[ProviderSpec], ...]
    deployments: tuple[Entry[DeploymentSpec], ...]
    routes: tuple[Entry[RouteSpec], ...]
    policies: tuple[Entry[PolicySpec], ...]
    rate_limits: tuple[Entry[RateLimitSpec], ...]
    budgets: tuple[Entry[BudgetSpec], ...]

    @model_validator(mode="after")
    def _in_order(self) -> Self:
        for name in type(self).model_fields:
            items = getattr(self, name)
            if isinstance(items, tuple):
                ids = [item.id for item in items]
                if ids != sorted(set(ids)):
                    raise ValueError(f"{name} must be in order of id, once each")
        return self

    def canonical(self) -> bytes:
        """The bytes that this config always has."""
        return canonical_json(self.model_dump(mode="json"))

    def sha256(self) -> str:
        return hashlib.sha256(self.canonical()).hexdigest()


class Snapshot(SnapshotModel):
    """A config with its version, as the control plane signs and sends it."""

    format: Literal[1]
    version: PositiveInt
    """Only goes up. A gateway refuses a lower one than it has."""
    sha256: Digest
    """Of `config` in its canonical form."""
    config: SnapshotConfig

    @model_validator(mode="after")
    def _hash_matches(self) -> Self:
        if self.config.sha256() != self.sha256:
            raise ValueError("the hash does not match the config")
        return self

    @classmethod
    def of(cls, config: SnapshotConfig, version: int) -> Snapshot:
        return cls(format=FORMAT, version=version, sha256=config.sha256(), config=config)

    def canonical(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))


CHANNEL: Final = "tallygate:config"
"""The Redis channel on which the control plane says that the config changed. The message says
nothing else: gateways poll for the snapshot, which is signed, and the channel is not."""


class SnapshotError(ValueError):
    """A snapshot that must not be used: badly signed, or not one this gateway can read."""


def read_signed(data: bytes, signature: str, secrets: InternalSecrets) -> Snapshot:
    """The snapshot in `data`, checked before any of it is parsed."""
    try:
        secrets.verify(data, signature)
    except SigningError as error:
        raise SnapshotError(str(error)) from None
    try:
        return Snapshot.model_validate_json(data)
    except ValidationError as error:
        # Signed but unreadable: made for another format, or by a broken control plane.
        problems = "; ".join(
            f"{'.'.join(map(str, problem['loc']))}: {problem['msg']}"
            for problem in error.errors(include_input=False, include_url=False)[:3]
        )
        raise SnapshotError(f"the snapshot cannot be read: {problems}") from None


def to_file(data: bytes, signature: str) -> bytes:
    """A signed snapshot as it is kept on disk: the signature on the first line."""
    return signature.encode() + b"\n" + data


def from_file(content: bytes, secrets: InternalSecrets) -> Snapshot:
    signature, newline, data = content.partition(b"\n")
    if not newline:
        raise SnapshotError("the file has no signature")
    try:
        text = signature.decode("ascii")
    except UnicodeDecodeError:
        raise SnapshotError("the file has no signature") from None
    return read_signed(data, text, secrets)


def canonical_json(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


class _HasId(Protocol):
    @property
    def id(self) -> UUID: ...


def in_order[Item: _HasId](items: Iterable[Item]) -> tuple[Item, ...]:
    """In the order a config needs."""
    return tuple(sorted(items, key=lambda item: item.id))
