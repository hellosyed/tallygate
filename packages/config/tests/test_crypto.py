"""Envelope encryption. Every key and secret here is made while the tests run."""

from __future__ import annotations

import base64
import dataclasses
import secrets
import uuid
from typing import TYPE_CHECKING

import pytest
from pydantic import SecretStr

from tallygate.config import crypto
from tallygate.config.crypto import (
    DecryptionError,
    Keyring,
    KeyringError,
    Sealed,
    UnknownKeyError,
    generate_key,
    rewrap,
    seal,
    unseal,
)
from tallygate.config.types import SecretSource

if TYPE_CHECKING:
    from pathlib import Path

ORG = uuid.uuid4()
CREDENTIAL = uuid.uuid4()


def keyring(count: int = 1) -> Keyring:
    return Keyring.parse(",".join(generate_key() for _ in range(count)))


def a_secret() -> SecretStr:
    return SecretStr(secrets.token_urlsafe(24))


def sealed_in(keys: Keyring, secret: SecretStr) -> Sealed:
    return seal(secret, org_id=ORG, credential_id=CREDENTIAL, keyring=keys)


def test_a_secret_opens_in_the_row_it_was_sealed_for() -> None:
    keys, secret = keyring(), a_secret()
    sealed = sealed_in(keys, secret)
    opened = unseal(sealed, org_id=ORG, credential_id=CREDENTIAL, keyring=keys)
    assert opened.get_secret_value() == secret.get_secret_value()
    assert sealed.kek_id == keys.current.id
    assert secret.get_secret_value().encode() not in sealed.ciphertext


def test_each_seal_is_different() -> None:
    keys, secret = keyring(), a_secret()
    first, second = sealed_in(keys, secret), sealed_in(keys, secret)
    assert first.ciphertext != second.ciphertext
    assert first.wrapped_dek != second.wrapped_dek


@pytest.mark.parametrize(
    ("org_id", "credential_id"),
    [(uuid.uuid4(), CREDENTIAL), (ORG, uuid.uuid4()), (CREDENTIAL, ORG)],
    ids=["another organisation", "another credential", "swapped ids"],
)
def test_a_secret_does_not_open_in_another_row(org_id: uuid.UUID, credential_id: uuid.UUID) -> None:
    keys = keyring()
    sealed = sealed_in(keys, a_secret())
    with pytest.raises(DecryptionError, match="does not decrypt"):
        unseal(sealed, org_id=org_id, credential_id=credential_id, keyring=keys)


def test_columns_cannot_be_mixed_between_rows() -> None:
    keys = keyring()
    one, two = sealed_in(keys, a_secret()), sealed_in(keys, a_secret())
    mixed = dataclasses.replace(one, wrapped_dek=two.wrapped_dek)
    with pytest.raises(DecryptionError):
        unseal(mixed, org_id=ORG, credential_id=CREDENTIAL, keyring=keys)


def with_column(sealed: Sealed, column: str, value: bytes) -> Sealed:
    if column == "ciphertext":
        return dataclasses.replace(sealed, ciphertext=value)
    return dataclasses.replace(sealed, wrapped_dek=value)


def flip(data: bytes, index: int) -> bytes:
    return data[:index] + bytes([data[index] ^ 1]) + data[index + 1 :]


@pytest.mark.parametrize("column", ["ciphertext", "wrapped_dek"])
@pytest.mark.parametrize("where", ["nonce", "body", "tag"])
def test_any_changed_byte_is_detected(column: str, where: str) -> None:
    keys = keyring()
    sealed = sealed_in(keys, a_secret())
    data: bytes = getattr(sealed, column)
    index = {"nonce": 1, "body": 1 + crypto.NONCE_BYTES, "tag": len(data) - 1}[where]
    changed = with_column(sealed, column, flip(data, index))
    with pytest.raises(DecryptionError, match="does not decrypt"):
        unseal(changed, org_id=ORG, credential_id=CREDENTIAL, keyring=keys)


@pytest.mark.parametrize(
    "broken",
    [b"", b"\x02" + bytes(40), b"\x01" + bytes(10)],
    ids=["empty", "unknown format", "too short"],
)
def test_broken_values_are_refused(broken: bytes) -> None:
    keys = keyring()
    sealed = sealed_in(keys, a_secret())
    for column in ("ciphertext", "wrapped_dek"):
        with pytest.raises(DecryptionError, match="not in a format"):
            unseal(
                with_column(sealed, column, broken),
                org_id=ORG,
                credential_id=CREDENTIAL,
                keyring=keys,
            )


def test_a_wrong_key_with_the_right_id_is_refused() -> None:
    keys = keyring()
    sealed = sealed_in(keys, a_secret())
    other = keyring()
    with pytest.raises(DecryptionError):
        unseal(
            dataclasses.replace(sealed, kek_id=other.current.id),
            org_id=ORG,
            credential_id=CREDENTIAL,
            keyring=other,
        )


def test_a_secret_from_a_key_that_is_gone_says_which_key() -> None:
    sealed = sealed_in(keyring(), a_secret())
    with pytest.raises(UnknownKeyError, match=sealed.kek_id):
        unseal(sealed, org_id=ORG, credential_id=CREDENTIAL, keyring=keyring())


def test_rotation_rewraps_without_touching_the_secret() -> None:
    old = keyring()
    secret = a_secret()
    sealed = sealed_in(old, secret)
    rotated = Keyring((keyring().current, *old.keys))

    # The old key still opens what it sealed.
    assert unseal(sealed, org_id=ORG, credential_id=CREDENTIAL, keyring=rotated) == secret

    moved = rewrap(sealed, org_id=ORG, credential_id=CREDENTIAL, keyring=rotated)
    assert moved.kek_id == rotated.current.id != sealed.kek_id
    assert moved.ciphertext == sealed.ciphertext
    assert moved.wrapped_dek != sealed.wrapped_dek

    # Once every row is moved, the old key can go.
    newest_only = Keyring((rotated.current,))
    assert unseal(moved, org_id=ORG, credential_id=CREDENTIAL, keyring=newest_only) == secret
    with pytest.raises(UnknownKeyError):
        unseal(sealed, org_id=ORG, credential_id=CREDENTIAL, keyring=newest_only)


def test_text_that_is_not_utf8_is_refused() -> None:
    keys = keyring()
    data_key = bytes(crypto.KEY_BYTES)
    sealed = Sealed(
        ciphertext=crypto._encrypt(
            data_key,
            b"\xff",
            crypto._context(crypto._SECRET_CONTEXT, ORG, CREDENTIAL),
        ),
        wrapped_dek=crypto._wrap(data_key, keys.current, ORG, CREDENTIAL),
        kek_id=keys.current.id,
    )
    with pytest.raises(DecryptionError, match="not text"):
        unseal(sealed, org_id=ORG, credential_id=CREDENTIAL, keyring=keys)


def test_nothing_secret_is_shown() -> None:
    keys, secret = keyring(), a_secret()
    sealed = sealed_in(keys, secret)
    shown = repr(keys) + repr(sealed) + repr(keys.current) + keys.current.id
    for material in (keys.current.material, sealed.ciphertext, sealed.wrapped_dek):
        assert material.hex() not in shown
        assert repr(material) not in shown
    assert base64.b64encode(keys.current.material).decode() not in shown
    assert secret.get_secret_value() not in repr(
        unseal(sealed, org_id=ORG, credential_id=CREDENTIAL, keyring=keys)
    )


def test_key_ids_are_stable_and_distinct() -> None:
    text = generate_key()
    assert Keyring.parse(text).current.id == Keyring.parse(text).current.id
    assert keyring().current.id != keyring().current.id
    assert len(keyring().current.id) == 16


def test_keys_are_read_newest_first() -> None:
    first, second, third = generate_key(), generate_key(), generate_key()
    keys = Keyring.parse(f"{first},\n {second}\n\n{third}\n")
    assert [key.id for key in keys.keys] == [
        Keyring.parse(k).current.id for k in (first, second, third)
    ]
    assert keys.find(keys.keys[2].id) is keys.keys[2]
    assert keys.find("0" * 16) is None


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "no key-encryption key"),
        ("not base64!", "key 1 is not base64"),
        (base64.b64encode(bytes(16)).decode(), "key 1 is not 32 bytes"),
    ],
    ids=["none", "not base64", "too short"],
)
def test_unusable_keys_are_refused(text: str, message: str) -> None:
    with pytest.raises(KeyringError, match=message):
        Keyring.parse(text)


def test_a_key_given_twice_is_refused() -> None:
    key = generate_key()
    with pytest.raises(KeyringError, match="twice"):
        Keyring.parse(f"{key},{key}")


def test_a_key_of_the_wrong_size_is_refused() -> None:
    with pytest.raises(KeyringError, match="32 bytes"):
        crypto.KeyEncryptionKey(bytes(31))


def test_keys_from_an_environment_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    key = generate_key()
    monkeypatch.setenv("TEST_KEYS", f"{key}\n")
    assert Keyring.load(SecretSource(env="TEST_KEYS")) == Keyring.parse(key)
    monkeypatch.setenv("TEST_KEYS", " ")
    with pytest.raises(KeyringError, match="TEST_KEYS is not set or empty"):
        Keyring.load(SecretSource(env="TEST_KEYS"))
    monkeypatch.delenv("TEST_KEYS")
    with pytest.raises(KeyringError, match="TEST_KEYS is not set or empty"):
        Keyring.load(SecretSource(env="TEST_KEYS"))


def test_keys_from_a_file(tmp_path: Path) -> None:
    key = generate_key()
    path = tmp_path / "keys"
    path.write_text(f"{key}\n")
    assert Keyring.load(SecretSource(file=str(path))) == Keyring.parse(key)
    with pytest.raises(KeyringError, match="cannot read file"):
        Keyring.load(SecretSource(file=str(tmp_path / "missing")))
    path.write_bytes(b"\xff\xfe")
    with pytest.raises(KeyringError, match="cannot read file"):
        Keyring.load(SecretSource(file=str(path)))
