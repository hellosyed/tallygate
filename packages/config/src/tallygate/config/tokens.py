"""Secrets the gateway issues: gateway keys, admin tokens, sessions and CSRF tokens (ADR 0018).

Only an HMAC of each secret is stored, keyed with a pepper that is not in the database. Each
purpose uses its own key derived from the pepper, so an HMAC made for one purpose never passes
for another. The data plane checks gateway keys with this module too.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
import secrets
import string
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Literal

from tallygate.config.types import UnreadableSecretError, read_secret

if TYPE_CHECKING:
    from tallygate.config.types import SecretSource

type Purpose = Literal["gateway key", "admin token", "session", "csrf", "sign in"]
type Kind = Literal["gateway key", "admin token"]

PEPPER_BYTES: Final = 32
PREFIX_LENGTH: Final = 8
SECRET_LENGTH: Final = 32
_ALPHABET: Final = string.ascii_letters + string.digits
_STARTS: Final[dict[Kind, str]] = {"gateway key": "tg-live-", "admin token": "tg-admin-"}
_SHAPE: Final = re.compile(
    rf"(?P<prefix>[A-Za-z0-9]{{{PREFIX_LENGTH}}})_(?P<secret>[A-Za-z0-9]{{{SECRET_LENGTH}}})"
)


class PepperError(ValueError):
    """The pepper is missing or not usable. The message holds no part of it."""


def random_text(length: int = SECRET_LENGTH) -> str:
    """Letters and digits, from the operating system's random source."""
    return "".join(secrets.choice(_ALPHABET) for _ in range(length))


def generate_pepper() -> str:
    """A new pepper, in the base64 form that `Pepper.parse` reads."""
    return base64.b64encode(secrets.token_bytes(PEPPER_BYTES)).decode()


@dataclass(frozen=True, slots=True)
class Pepper:
    """The key behind every stored HMAC."""

    material: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if len(self.material) != PEPPER_BYTES:
            raise PepperError(f"the pepper must be {PEPPER_BYTES} bytes")

    @classmethod
    def parse(cls, text: str) -> Pepper:
        try:
            material = base64.b64decode(text.strip(), validate=True)
        except (binascii.Error, ValueError):
            raise PepperError("the pepper is not base64") from None
        if len(material) != PEPPER_BYTES:
            raise PepperError(f"the pepper is not {PEPPER_BYTES} bytes long")
        return cls(material)

    @classmethod
    def load(cls, source: SecretSource) -> Pepper:
        try:
            return cls.parse(read_secret(source))
        except UnreadableSecretError as error:
            raise PepperError(str(error)) from None

    def digest(self, purpose: Purpose, secret: str) -> bytes:
        """The HMAC-SHA256 of a secret, for one purpose. 32 bytes."""
        key = hmac.new(self.material, b"tallygate " + purpose.encode(), hashlib.sha256).digest()
        return hmac.new(key, secret.encode(), hashlib.sha256).digest()

    def matches(self, purpose: Purpose, secret: str, stored: bytes) -> bool:
        """Whether `secret` is the one whose HMAC was stored, in constant time."""
        return hmac.compare_digest(self.digest(purpose, secret), stored)


@dataclass(frozen=True, slots=True)
class Issued:
    """A new gateway key or admin token. `text` is shown once, then only `prefix` is."""

    prefix: str
    secret: str = field(repr=False)
    text: str = field(repr=False)


def issue(kind: Kind) -> Issued:
    """A new token with a random prefix and secret."""
    prefix, secret = random_text(PREFIX_LENGTH), random_text(SECRET_LENGTH)
    return Issued(prefix=prefix, secret=secret, text=f"{_STARTS[kind]}{prefix}_{secret}")


def parse(kind: Kind, text: str) -> tuple[str, str] | None:
    """The prefix and secret of a token of this kind, or `None` if it is not one."""
    start = _STARTS[kind]
    if not text.startswith(start):
        return None
    found = _SHAPE.fullmatch(text, len(start))
    return None if found is None else (found["prefix"], found["secret"])
