"""Envelope encryption for provider credentials (ADR 0017).

Each credential has its own data key. The secret is encrypted with it, and the data key with
a key-encryption key that is never stored next to them. The organisation and the credential
are authenticated data for both, so a ciphertext only opens in the row it was made for.

Nothing here puts a key, a secret or a ciphertext in an error message or a `repr`.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr

if TYPE_CHECKING:
    from uuid import UUID

    from tallygate.config.types import SecretSource

KEY_BYTES: Final = 32
"""AES-256."""
NONCE_BYTES: Final = 12
"""96 bits, as NIST recommends for GCM."""
FORMAT: Final = b"\x01"
"""The first byte of every ciphertext and wrapped key, so the format can change later."""

_SECRET_CONTEXT: Final = b"tallygate credential\x00"
_DATA_KEY_CONTEXT: Final = b"tallygate data key\x00"
_KEY_ID_CONTEXT: Final = b"tallygate key id"


class CredentialError(Exception):
    """A credential could not be sealed or opened. The message holds no secret."""


class UnknownKeyError(CredentialError):
    """The key-encryption key that wrapped this credential is not in the keyring."""


class DecryptionError(CredentialError):
    """The credential does not open: it was changed, moved to another row, or is broken."""


class KeyringError(CredentialError):
    """The key-encryption keys given are not usable."""


@dataclass(frozen=True, slots=True)
class KeyEncryptionKey:
    """A key that wraps data keys. Its id is derived from it and says nothing about it."""

    material: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if len(self.material) != KEY_BYTES:
            raise KeyringError(f"a key-encryption key must be {KEY_BYTES} bytes")

    @property
    def id(self) -> str:
        digest = hmac.new(self.material, _KEY_ID_CONTEXT, hashlib.sha256).digest()
        return digest[:8].hex()


def generate_key() -> str:
    """A new key-encryption key, in the base64 form that `Keyring.parse` reads."""
    return base64.b64encode(secrets.token_bytes(KEY_BYTES)).decode()


@dataclass(frozen=True, slots=True)
class Keyring:
    """Key-encryption keys, newest first. The newest wraps; all of them unwrap."""

    keys: tuple[KeyEncryptionKey, ...]

    def __post_init__(self) -> None:
        if not self.keys:
            raise KeyringError("no key-encryption key was given")
        ids = [key.id for key in self.keys]
        if len(set(ids)) != len(ids):
            raise KeyringError("the same key-encryption key is given twice")

    @classmethod
    def parse(cls, text: str) -> Keyring:
        """Keys in base64, separated by commas or line breaks, newest first."""
        keys: list[KeyEncryptionKey] = []
        for number, part in enumerate(text.replace(",", "\n").split(), start=1):
            try:
                material = base64.b64decode(part, validate=True)
            except (binascii.Error, ValueError):
                raise KeyringError(f"key-encryption key {number} is not base64") from None
            if len(material) != KEY_BYTES:
                raise KeyringError(f"key-encryption key {number} is not {KEY_BYTES} bytes long")
            keys.append(KeyEncryptionKey(material))
        return cls(tuple(keys))

    @classmethod
    def load(cls, source: SecretSource) -> Keyring:
        """Read the keys from an environment variable or a file."""
        if source.env is not None:
            text = os.environ.get(source.env, "")
            place = f"environment variable {source.env}"
        else:
            path = Path(source.file or "")
            place = f"file {path}"
            try:
                text = path.read_text()
            except (OSError, UnicodeDecodeError):
                raise KeyringError(f"cannot read {place}") from None
        if not text.strip():
            raise KeyringError(f"{place} is not set or empty")
        return cls.parse(text)

    @property
    def current(self) -> KeyEncryptionKey:
        return self.keys[0]

    def find(self, kek_id: str) -> KeyEncryptionKey | None:
        return next((key for key in self.keys if key.id == kek_id), None)


@dataclass(frozen=True, slots=True)
class Sealed:
    """A credential as it is stored: the three columns of `credentials`."""

    ciphertext: bytes = field(repr=False)
    wrapped_dek: bytes = field(repr=False)
    kek_id: str


def seal(secret: SecretStr, *, org_id: UUID, credential_id: UUID, keyring: Keyring) -> Sealed:
    """Encrypt a secret for one credential, under a new data key."""
    data_key = AESGCM.generate_key(bit_length=KEY_BYTES * 8)
    plaintext = secret.get_secret_value().encode()
    return Sealed(
        ciphertext=_encrypt(data_key, plaintext, _context(_SECRET_CONTEXT, org_id, credential_id)),
        wrapped_dek=_wrap(data_key, keyring.current, org_id, credential_id),
        kek_id=keyring.current.id,
    )


def unseal(sealed: Sealed, *, org_id: UUID, credential_id: UUID, keyring: Keyring) -> SecretStr:
    """Decrypt a credential, in the row it was sealed for."""
    data_key = _unwrap(sealed, keyring, org_id, credential_id)
    aad = _context(_SECRET_CONTEXT, org_id, credential_id)
    plaintext = _decrypt(data_key, sealed.ciphertext, aad, credential_id)
    try:
        return SecretStr(plaintext.decode())
    except UnicodeDecodeError:
        raise DecryptionError(f"credential {credential_id} is not text") from None


def rewrap(sealed: Sealed, *, org_id: UUID, credential_id: UUID, keyring: Keyring) -> Sealed:
    """Wrap the data key again with the newest key-encryption key. The secret stays sealed."""
    data_key = _unwrap(sealed, keyring, org_id, credential_id)
    return Sealed(
        ciphertext=sealed.ciphertext,
        wrapped_dek=_wrap(data_key, keyring.current, org_id, credential_id),
        kek_id=keyring.current.id,
    )


def _context(purpose: bytes, org_id: UUID, credential_id: UUID) -> bytes:
    return FORMAT + purpose + org_id.bytes + credential_id.bytes


def _encrypt(key: bytes, plaintext: bytes, aad: bytes) -> bytes:
    nonce = secrets.token_bytes(NONCE_BYTES)
    return FORMAT + nonce + AESGCM(key).encrypt(nonce, plaintext, aad)


def _decrypt(key: bytes, sealed: bytes, aad: bytes, credential_id: UUID) -> bytes:
    if not sealed.startswith(FORMAT) or len(sealed) < len(FORMAT) + NONCE_BYTES + 16:
        raise DecryptionError(f"credential {credential_id} is not in a format this version reads")
    nonce = sealed[len(FORMAT) : len(FORMAT) + NONCE_BYTES]
    try:
        return AESGCM(key).decrypt(nonce, sealed[len(FORMAT) + NONCE_BYTES :], aad)
    except InvalidTag:
        raise DecryptionError(f"credential {credential_id} does not decrypt in this row") from None


def _wrap(data_key: bytes, kek: KeyEncryptionKey, org_id: UUID, credential_id: UUID) -> bytes:
    return _encrypt(kek.material, data_key, _context(_DATA_KEY_CONTEXT, org_id, credential_id))


def _unwrap(sealed: Sealed, keyring: Keyring, org_id: UUID, credential_id: UUID) -> bytes:
    kek = keyring.find(sealed.kek_id)
    if kek is None:
        raise UnknownKeyError(
            f"credential {credential_id} was sealed with key-encryption key {sealed.kek_id},"
            " which is not configured"
        )
    aad = _context(_DATA_KEY_CONTEXT, org_id, credential_id)
    return _decrypt(kek.material, sealed.wrapped_dek, aad, credential_id)
