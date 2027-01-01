"""What each limit does while Redis is gone (ADR 0012), and that it goes on when it is back.

The gateway reaches Redis through a door that the test can close. That it is without Redis will
also show in a metric, once the gateway has metrics.
"""

from __future__ import annotations

import json
import socket
import threading
from contextlib import ExitStack, suppress
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx2
import pytest

from tallygate.config import tokens
from tallygate.testing.processes import fake_provider, gateway
from tallygate.testing.server import eventually
from tallygate.testing.snapshots import Secrets, snapshot_of, write_snapshot

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.e2e

SECRETS = Secrets()
STRICT = tokens.issue("gateway key")
"""Has a budget that fails closed."""
LENIENT = tokens.issue("gateway key")
"""Has a rate limit that fails open."""
FREE = tokens.issue("gateway key")
"""Has no limit."""

DOCUMENTS = """\
apiVersion: tallygate.dev/v1alpha1
kind: Provider
metadata: {{name: fake}}
spec: {{type: fake, baseUrl: "{url}/v1"}}
---
apiVersion: tallygate.dev/v1alpha1
kind: Deployment
metadata: {{name: chat}}
spec:
  provider: fake
  upstreamModel: fake/tokens=2
  capabilities: [chat]
  maxOutputTokens: 100
  pricing: {{inputUsdPerMillion: 1, outputUsdPerMillion: 1}}
---
apiVersion: tallygate.dev/v1alpha1
kind: Route
metadata: {{name: chat}}
spec: {{targets: [{{deployment: chat}}]}}
---
apiVersion: tallygate.dev/v1alpha1
kind: Budget
metadata: {{name: strict}}
spec: {{scope: {{key: {strict}}}, period: month, limitUsd: 1, onStoreFailure: fail_closed}}
---
apiVersion: tallygate.dev/v1alpha1
kind: RateLimit
metadata: {{name: lenient}}
spec: {{scope: {{key: {lenient}}}, requestsPerMinute: 3}}
"""


class Door:
    """Passes connections on to another address while it is open."""

    def __init__(self, host: str, port: int) -> None:
        self._target = (host, port)
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._listener.getsockname()[1]
        self._is_open = True
        self._sockets: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                near, _ = self._listener.accept()
            except OSError:
                return
            if not self._is_open:
                near.close()
                continue
            far = socket.create_connection(self._target)
            self._sockets += [near, far]
            for source, sink in ((near, far), (far, near)):
                threading.Thread(target=self._pass_on, args=(source, sink), daemon=True).start()

    @staticmethod
    def _pass_on(source: socket.socket, sink: socket.socket) -> None:
        with suppress(OSError):
            while data := source.recv(65536):
                sink.sendall(data)
        for one in (source, sink):
            with suppress(OSError):
                one.shutdown(socket.SHUT_RDWR)

    def open(self) -> None:
        self._is_open = True

    def shut(self) -> None:
        self._is_open = False
        for one in self._sockets:
            with suppress(OSError):
                one.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        self.shut()
        self._listener.close()
        for one in self._sockets:
            one.close()


@pytest.fixture(scope="module")
def door(redis_url: str) -> Iterator[Door]:
    address = urlsplit(redis_url)
    assert address.hostname is not None
    assert address.port is not None
    door = Door(address.hostname, address.port)
    yield door
    door.close()


@pytest.fixture(scope="module")
def url(door: Door, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    with ExitStack() as stack:
        provider = stack.enter_context(fake_provider())
        kept = tmp_path_factory.mktemp("state") / "snapshot"
        documents = DOCUMENTS.format(
            url=provider, strict=json.dumps(STRICT.prefix), lenient=json.dumps(LENIENT.prefix)
        )
        write_snapshot(kept, snapshot_of(documents, SECRETS, (STRICT, LENIENT, FREE)), SECRETS)
        redis = f"redis://127.0.0.1:{door.port}/0"
        yield stack.enter_context(gateway(kept, SECRETS, REDIS_URL=redis)).url


def test_redis_goes_away_and_comes_back(url: str, door: Door) -> None:
    def ask(key: tokens.Issued) -> tuple[int, str | None]:
        answer = httpx2.post(
            f"{url}/v1/chat/completions",
            json={"model": "chat", "messages": [{"role": "user", "content": "hi"}]},
            headers={"authorization": f"Bearer {key.text}"},
            trust_env=False,
        )
        return answer.status_code, answer.json().get("error", {}).get("code")

    for key in (STRICT, LENIENT, FREE):
        assert ask(key) == (200, None)

    door.shut()
    for _ in range(2):
        assert ask(STRICT) == (503, "limits_unavailable")
    # Counted by the gateway itself from here, which starts with the whole limit.
    for _ in range(3):
        assert ask(LENIENT) == (200, None)
    assert ask(LENIENT) == (429, "rate_limit_exceeded")
    for _ in range(5):
        assert ask(FREE) == (200, None)

    door.open()
    eventually(lambda: ask(STRICT) == (200, None))
    assert ask(LENIENT) == (200, None)
