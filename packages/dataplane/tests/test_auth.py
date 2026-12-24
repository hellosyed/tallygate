"""Gateway keys, checked against the snapshot (ADR 0021)."""

from __future__ import annotations

from datetime import timedelta
from ipaddress import ip_network
from typing import TYPE_CHECKING

import httpx2
import pytest

from tallygate.config import crypto, tokens
from tallygate.config.snapshot import Snapshot
from tallygate.dataplane.app import Dataplane
from tallygate.dataplane.auth import Authenticator
from tallygate.dataplane.runtime import Current, build_runtime

from .test_snapshots import CLOCK, PEPPER, Client, config, key_of

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping

pytestmark = pytest.mark.anyio

ROUTES: dict[str, Mapping[str, object]] = {
    "chat": {"targets": [{"deployment": "small"}]},
    "other": {"targets": [{"deployment": "small"}]},
}
ISSUED = tokens.issue("gateway key")
MESSAGES = [{"role": "user", "content": "hi"}]


async def gateway(
    key: dict[str, object], *, peer: str = "203.0.113.9", trusted: str | None = None
) -> AsyncIterator[httpx2.AsyncClient]:
    keyring = crypto.Keyring.parse(crypto.generate_key())
    snapshot = Snapshot.of(config(keyring, routes=ROUTES, extra={"keys": [key]}), 1)
    current = Current(Client, CLOCK, build_runtime(snapshot, keyring, CLOCK))
    proxies = () if trusted is None else (ip_network(trusted),)
    authenticator = Authenticator(PEPPER, proxies, CLOCK)
    app = Dataplane(current, max_request_bytes=10_000, authenticator=authenticator).app()
    transport = httpx2.ASGITransport(app=app, client=(peer, 1234))
    async with httpx2.AsyncClient(transport=transport, base_url="http://gateway.test") as client:
        yield client


@pytest.fixture
async def client() -> AsyncIterator[httpx2.AsyncClient]:
    async for found in gateway(key_of(ISSUED)):
        yield found


def bearer(text: str) -> dict[str, str]:
    return {"authorization": f"Bearer {text}"}


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"authorization": ISSUED.text},
        {"authorization": f"Basic {ISSUED.text}"},
        bearer(ISSUED.text + "x"),
        bearer(ISSUED.text.replace(ISSUED.prefix, "a" * len(ISSUED.prefix))),
        bearer("sk-not-ours"),
    ],
    ids=["none", "no scheme", "basic", "wrong secret", "unknown prefix", "other kind"],
)
async def test_without_a_valid_key(client: httpx2.AsyncClient, headers: dict[str, str]) -> None:
    for answer in (
        await client.get("/v1/models", headers=headers),
        await client.post("/v1/chat/completions", json={"model": "chat"}, headers=headers),
    ):
        assert answer.status_code == 401
        assert answer.json()["error"]["code"] == "invalid_api_key"
        assert ISSUED.secret not in answer.text


async def test_the_key_is_checked_before_the_body(client: httpx2.AsyncClient) -> None:
    answer = await client.post("/v1/chat/completions", content=b"not json")
    assert answer.status_code == 401


async def test_a_valid_key(client: httpx2.AsyncClient) -> None:
    answer = await client.get("/v1/models", headers=bearer(ISSUED.text))
    assert answer.status_code == 200
    assert [model["id"] for model in answer.json()["data"]] == ["chat", "other"]
    # Lower case `bearer` is fine too.
    answer = await client.get("/v1/models", headers={"authorization": f"bearer {ISSUED.text}"})
    assert answer.status_code == 200


async def test_an_expired_key() -> None:
    expired = (CLOCK.now() - timedelta(seconds=1)).isoformat()
    async for client in gateway(key_of(ISSUED, expiresAt=expired)):
        answer = await client.get("/v1/models", headers=bearer(ISSUED.text))
        assert answer.status_code == 401
        assert "expired" in answer.json()["error"]["message"]


async def test_scopes() -> None:
    async for client in gateway(key_of(ISSUED, scopes=["embeddings"])):
        headers = bearer(ISSUED.text)
        models = await client.get("/v1/models", headers=headers)
        assert (models.status_code, models.json()["error"]["code"]) == (403, "permission_denied")
        body = {"model": "chat", "messages": MESSAGES}
        chat = await client.post("/v1/chat/completions", json=body, headers=headers)
        assert chat.status_code == 403
        embedding = await client.post(
            "/v1/embeddings", json={"model": "chat", "input": "hi"}, headers=headers
        )
        # Allowed, but `chat` does not embed.
        assert embedding.status_code == 400


async def test_allowed_routes() -> None:
    async for client in gateway(key_of(ISSUED, allowedRoutes=["other"])):
        headers = bearer(ISSUED.text)
        models = await client.get("/v1/models", headers=headers)
        assert [model["id"] for model in models.json()["data"]] == ["other"]
        body = {"model": "chat", "messages": MESSAGES}
        chat = await client.post("/v1/chat/completions", json=body, headers=headers)
        assert (chat.status_code, chat.json()["error"]["code"]) == (403, "permission_denied")
        # A route the key may not use looks the same whether it exists or not.
        body = {"model": "nothing", "messages": MESSAGES}
        missing = await client.post("/v1/chat/completions", json=body, headers=headers)
        assert missing.status_code == 403


@pytest.mark.parametrize(
    ("peer", "trusted", "forwarded", "allowed"),
    [
        ("203.0.113.9", None, None, True),
        ("198.51.100.1", None, None, False),
        # Not from a trusted proxy: the header is ignored.
        ("198.51.100.1", None, "203.0.113.9", False),
        ("10.0.0.5", "10.0.0.0/8", "203.0.113.9", True),
        ("10.0.0.5", "10.0.0.0/8", "203.0.113.9, 198.51.100.1", False),
        # Written by the client, left of what the proxy saw.
        ("10.0.0.5", "10.0.0.0/8", "203.0.113.9, 198.51.100.1, 10.0.0.7", False),
    ],
)
async def test_ip_allowlist(
    peer: str, trusted: str | None, forwarded: str | None, allowed: bool
) -> None:
    key = key_of(ISSUED, ipAllowlist=["203.0.113.0/24"])
    async for client in gateway(key, peer=peer, trusted=trusted):
        headers = bearer(ISSUED.text)
        if forwarded is not None:
            headers["x-forwarded-for"] = forwarded
        answer = await client.get("/v1/models", headers=headers)
        assert answer.status_code == (200 if allowed else 403)


async def test_without_an_authenticator_keys_are_needed() -> None:
    keyring = crypto.Keyring.parse(crypto.generate_key())
    snapshot = Snapshot.of(config(keyring, routes=ROUTES), 1)
    current = Current(Client, CLOCK, build_runtime(snapshot, keyring, CLOCK))
    app = Dataplane(current, max_request_bytes=1000).app()
    transport = httpx2.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx2.AsyncClient(transport=transport, base_url="http://gateway.test") as client:
        answer = await client.get("/v1/models")
        assert answer.status_code == 500
