"""Signing snapshots, and the token a gateway fetches them with (ADR 0021).

Both come from one shared secret, the internal secret, set on the control plane and every
gateway. They are derived from it under different labels, so that somebody who reads the token
on the network cannot sign snapshots with it.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from tallygate.config.types import UnreadableSecretError, read_secret

if TYPE_CHECKING:
    from tallygate.config.types import SecretSource

SECRET_BYTES: Final = 32
SCHEME: Final = "v1"
"""Written before the signature, so that a later scheme can be told apart."""


class SigningError(ValueError):
    """The internal secret is not usable, or a signature does not match. The message holds no
    part of the secret."""


def generate_internal_secret() -> str:
    """A new internal secret, in the base64 form that `InternalSecrets.parse` reads."""
    return base64.b64encode(secrets.token_bytes(SECRET_BYTES)).decode()


@dataclass(frozen=True, slots=True)
class InternalSecret:
    material: bytes = field(repr=False)

    def derive(self, label: str) -> bytes:
        return hmac.new(self.material, b"tallygate " + label.encode(), hashlib.sha256).digest()


@dataclass(frozen=True, slots=True)
class InternalSecrets:
    """Newest first: the newest signs and makes the token, and all of them are accepted."""

    secrets: tuple[InternalSecret, ...]

    def __post_init__(self) -> None:
        if not self.secrets:
            raise SigningError("no internal secret was given")

    @classmethod
    def parse(cls, text: str) -> InternalSecrets:
        """Secrets in base64, separated by commas or line breaks, newest first."""
        found: list[InternalSecret] = []
        for number, part in enumerate(text.replace(",", "\n").split(), start=1):
            try:
                material = base64.b64decode(part, validate=True)
            except (binascii.Error, ValueError):
                raise SigningError(f"internal secret {number} is not base64") from None
            if len(material) != SECRET_BYTES:
                raise SigningError(f"internal secret {number} is not {SECRET_BYTES} bytes long")
            found.append(InternalSecret(material))
        if len({secret.material for secret in found}) != len(found):
            raise SigningError("the same internal secret is given twice")
        return cls(tuple(found))

    @classmethod
    def load(cls, source: SecretSource) -> InternalSecrets:
        try:
            return cls.parse(read_secret(source))
        except UnreadableSecretError as error:
            raise SigningError(str(error)) from None

    def sign(self, data: bytes) -> str:
        """The signature of exactly these bytes, as `v1=<hex>`."""
        return f"{SCHEME}={_mac(self.secrets[0], data)}"

    def verify(self, data: bytes, signature: str) -> None:
        """Raise `SigningError` unless one of the secrets signed exactly these bytes."""
        scheme, _, given = signature.strip().partition("=")
        if scheme != SCHEME:
            raise SigningError("the signature is not in a known scheme")
        # Every secret is tried, so the time taken does not say which one matched.
        matched = False
        for secret in self.secrets:
            matched |= hmac.compare_digest(_mac(secret, data).encode(), given.encode())
        if not matched:
            raise SigningError("the signature does not match")

    def token(self) -> str:
        """What a gateway sends to fetch snapshots."""
        return self.secrets[0].derive("snapshot token").hex()

    def accepts_token(self, token: str) -> bool:
        matched = False
        for secret in self.secrets:
            expected = secret.derive("snapshot token").hex().encode()
            matched |= hmac.compare_digest(expected, token.encode())
        return matched


def _mac(secret: InternalSecret, data: bytes) -> str:
    return hmac.new(secret.derive("snapshot signature"), data, hashlib.sha256).hexdigest()
