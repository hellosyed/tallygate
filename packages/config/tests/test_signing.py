"""Signed snapshots, and the token that fetches them (ADR 0021)."""

from __future__ import annotations

import json
import uuid

import pytest

from tallygate.config.signing import InternalSecrets, SigningError, generate_internal_secret
from tallygate.config.snapshot import (
    Snapshot,
    SnapshotConfig,
    SnapshotError,
    from_file,
    read_signed,
    to_file,
)


def secrets(*texts: str) -> InternalSecrets:
    return InternalSecrets.parse("\n".join(texts))


def snapshot() -> bytes:
    empty: dict[str, object] = {"org": str(uuid.UUID(int=1))}
    for name in ("keys", "credentials", "providers", "deployments", "routes", "policies"):
        empty[name] = []
    empty |= {"rateLimits": [], "budgets": []}
    return Snapshot.of(SnapshotConfig.model_validate_json(json.dumps(empty)), 7).canonical()


def test_a_signature_covers_every_byte() -> None:
    keys = secrets(generate_internal_secret())
    data = snapshot()
    signature = keys.sign(data)
    assert signature.startswith("v1=")
    keys.verify(data, signature)
    assert read_signed(data, signature, keys).version == 7
    for changed in (data.replace(b'"version":7', b'"version":8'), data + b" "):
        with pytest.raises(SnapshotError, match="does not match"):
            read_signed(changed, signature, keys)


@pytest.mark.parametrize("signature", ["v2=00", "nonsense", "v1=" + "0" * 64, "v1=é"])
def test_signatures_that_do_not_match(signature: str) -> None:
    with pytest.raises(SigningError):
        secrets(generate_internal_secret()).verify(b"{}", signature)


def test_another_secret_does_not_match() -> None:
    data = snapshot()
    signature = secrets(generate_internal_secret()).sign(data)
    with pytest.raises(SigningError, match="does not match"):
        secrets(generate_internal_secret()).verify(data, signature)


def test_secrets_can_be_changed_without_downtime() -> None:
    old, new = generate_internal_secret(), generate_internal_secret()
    data = snapshot()
    before, during = secrets(old), secrets(new, old)
    during.verify(data, before.sign(data))
    assert during.accepts_token(before.token())
    # The newest one signs and makes the token.
    secrets(new).verify(data, during.sign(data))
    assert during.token() == secrets(new).token()
    assert not secrets(new).accepts_token(before.token())


def test_the_token_cannot_sign() -> None:
    keys = secrets(generate_internal_secret())
    data = snapshot()
    assert keys.token() not in keys.sign(data)
    with pytest.raises(SigningError):
        keys.verify(data, f"v1={keys.token()}")


def test_a_signed_snapshot_that_cannot_be_read() -> None:
    keys = secrets(generate_internal_secret())
    data = snapshot().replace(b'"format":1', b'"format":2')
    with pytest.raises(SnapshotError, match="cannot be read"):
        read_signed(data, keys.sign(data), keys)


def test_on_disk() -> None:
    keys = secrets(generate_internal_secret())
    data = snapshot()
    content = to_file(data, keys.sign(data))
    assert from_file(content, keys).canonical() == data
    for wrong in (data, content[:-2] + b"1}", b"\xff\n" + data):
        with pytest.raises(SnapshotError):
            from_file(wrong, keys)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "no internal secret"),
        ("not base64!", "is not base64"),
        ("AAAA", "not 32 bytes"),
    ],
)
def test_unusable_secrets(text: str, message: str) -> None:
    with pytest.raises(SigningError, match=message):
        InternalSecrets.parse(text)
    one = generate_internal_secret()
    with pytest.raises(SigningError, match="twice"):
        InternalSecrets.parse(f"{one},{one}")
    assert one not in repr(InternalSecrets.parse(one))
