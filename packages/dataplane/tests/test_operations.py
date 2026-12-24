"""What an operator needs from the data plane."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, override
from uuid import UUID

import httpx2
import pytest

from tallygate.core.clock import SystemClock
from tallygate.dataplane.app import Dataplane
from tallygate.dataplane.runtime import Current
from tallygate.providers.http import RawResponse, UpstreamClient, UpstreamRequest
from tallygate.testing.server import running

from .conftest import authenticator, with_key

if TYPE_CHECKING:
    from tallygate.dataplane.runtime import Runtime

CHAT = "/v1/chat/completions"
MESSAGES = [{"role": "user", "content": "hello"}]


@pytest.mark.parametrize("path", ["/healthz", "/readyz"])
def test_health(client: httpx2.Client, path: str) -> None:
    response = client.get(path)
    assert (response.status_code, response.json()) == (200, {"status": "ok"})
    assert client.head(path).status_code == 200


@pytest.mark.parametrize(
    ("method", "path", "body", "status"),
    [
        ("GET", "/v1/models", None, 200),
        ("POST", CHAT, {"model": "chat", "messages": MESSAGES}, 200),
        ("POST", CHAT, {"model": "chat", "messages": MESSAGES, "stream": True}, 200),
        ("POST", CHAT, {"model": "status-429", "messages": MESSAGES}, 429),
        ("POST", CHAT, {}, 400),
        ("GET", "/nothing", None, 404),
    ],
)
def test_every_response_has_an_id(
    client: httpx2.Client, method: str, path: str, body: object, status: int
) -> None:
    response = client.request(method, path, json=body, headers={"x-request-id": "mine"})
    assert response.status_code == status
    request_id = UUID(response.headers["x-tallygate-request-id"])
    assert request_id.version == 7
    made = datetime.fromtimestamp((request_id.int >> 80) / 1000, UTC)
    assert abs(datetime.now(UTC) - made) < timedelta(minutes=1)
    assert response.headers["x-request-id"] == str(request_id)


def test_ids_differ(client: httpx2.Client) -> None:
    ids = {client.get("/healthz").headers["x-request-id"] for _ in range(3)}
    assert len(ids) == 3


class BrokenClient(UpstreamClient):
    @override
    async def _open(self, request: UpstreamRequest, connect_timeout: float) -> RawResponse:
        raise RuntimeError("a private detail")

    @override
    async def aclose(self) -> None:
        pass


def test_a_bug_is_an_anonymous_500_with_an_id(runtime: Runtime) -> None:
    current = Current(BrokenClient, SystemClock(), runtime)
    dataplane = Dataplane(current, authenticator(), max_request_bytes=1000)
    with running(with_key(dataplane.app())) as url:
        body = {"model": "chat", "messages": MESSAGES}
        response = httpx2.post(url + CHAT, json=body, trust_env=False)
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert "private" not in response.text
    assert UUID(response.headers["x-request-id"]).version == 7
