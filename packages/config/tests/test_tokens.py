"""Secrets the gateway issues. Every pepper and token here is made while the tests run."""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING

import pytest

from tallygate.config.tokens import (
    PREFIX_LENGTH,
    SECRET_LENGTH,
    Pepper,
    PepperError,
    generate_pepper,
    issue,
    parse,
    random_text,
)
from tallygate.config.types import SecretSource

if TYPE_CHECKING:
    from pathlib import Path

    from tallygate.config.tokens import Kind


def pepper() -> Pepper:
    return Pepper.parse(generate_pepper())


@pytest.mark.parametrize(
    ("kind", "start"), [("gateway key", "tg-live-"), ("admin token", "tg-admin-")]
)
def test_tokens_have_a_prefix_and_a_secret(kind: Kind, start: str) -> None:
    token = issue(kind)
    assert token.text == f"{start}{token.prefix}_{token.secret}"
    assert (len(token.prefix), len(token.secret)) == (PREFIX_LENGTH, SECRET_LENGTH)
    assert parse(kind, token.text) == (token.prefix, token.secret)
    assert token.secret not in repr(token)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "tg-admin-abcdefgh_" + "a" * SECRET_LENGTH,
        "tg-live-abcdefg_" + "a" * SECRET_LENGTH,
        "tg-live-abcdefgh_" + "a" * (SECRET_LENGTH - 1),
        "tg-live-abcdefgh_" + "a" * (SECRET_LENGTH + 1),
        "tg-live-abcdefgh-" + "a" * SECRET_LENGTH,
        "tg-live-abcdefgh_" + "a" * (SECRET_LENGTH - 1) + "!",
        "tg-live-abcdefgh_" + "a" * SECRET_LENGTH + "\n",
    ],
    ids=[
        "empty",
        "other kind",
        "short prefix",
        "short",
        "long",
        "no underscore",
        "symbol",
        "newline",
    ],
)
def test_other_text_is_not_a_gateway_key(text: str) -> None:
    assert parse("gateway key", text) is None


def test_random_text_differs() -> None:
    assert len({random_text() for _ in range(100)}) == 100
    assert random_text(5).isalnum()


def test_each_purpose_has_its_own_digest() -> None:
    keys, secret = pepper(), random_text()
    digests = {
        keys.digest(purpose, secret)
        for purpose in ("gateway key", "admin token", "session", "csrf")
    }
    assert len(digests) == 4
    assert all(len(digest) == 32 for digest in digests)
    assert keys.matches("session", secret, keys.digest("session", secret))
    assert not keys.matches("csrf", secret, keys.digest("session", secret))
    assert not keys.matches("session", random_text(), keys.digest("session", secret))
    assert not pepper().matches("session", secret, keys.digest("session", secret))


def test_the_pepper_is_not_shown() -> None:
    keys = pepper()
    assert keys.material.hex() not in repr(keys)
    assert base64.b64encode(keys.material).decode() not in repr(keys)


@pytest.mark.parametrize(
    ("text", "message"),
    [("not base64!", "not base64"), (base64.b64encode(bytes(16)).decode(), "not 32 bytes")],
)
def test_unusable_peppers_are_refused(text: str, message: str) -> None:
    with pytest.raises(PepperError, match=message):
        Pepper.parse(text)
    with pytest.raises(PepperError, match="32 bytes"):
        Pepper(bytes(31))


def test_the_pepper_from_an_environment_variable_or_a_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    text = generate_pepper()
    monkeypatch.setenv("TEST_PEPPER", f"{text}\n")
    assert Pepper.load(SecretSource(env="TEST_PEPPER")) == Pepper.parse(text)
    path = tmp_path / "pepper"
    path.write_text(text)
    assert Pepper.load(SecretSource(file=str(path))) == Pepper.parse(text)
    monkeypatch.delenv("TEST_PEPPER")
    with pytest.raises(PepperError, match="TEST_PEPPER is not set or empty"):
        Pepper.load(SecretSource(env="TEST_PEPPER"))
