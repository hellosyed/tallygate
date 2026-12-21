"""A provider made of canned answers, for testing adapters without a network."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, override

from tallygate.core.clock import ManualClock
from tallygate.core.openai.chat import ChatCompletionRequest
from tallygate.providers.adapter import Deployment, Endpoint
from tallygate.providers.http import RawResponse, Timeouts, UpstreamClient, UpstreamRequest
from tallygate.providers.sse import SSEDecoder

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping, Sequence

    from pydantic import JsonValue

    from tallygate.core.openai.chat import CompletionUsage
    from tallygate.providers.adapter import ProviderAdapter, StreamPart

NOW = datetime(2026, 12, 21, tzinfo=UTC)
TIMEOUTS = Timeouts(connect=5, first_byte=5, idle=5, total=5)


DEPLOYMENT = Deployment(model="upstream-model", timeouts=TIMEOUTS, max_output_tokens=1000)


class CannedClient(UpstreamClient):
    """Gives the same answer to every request, and keeps the requests."""

    def __init__(
        self, *pieces: bytes, status: int = 200, headers: Mapping[str, str] | None = None
    ) -> None:
        self.requests: list[UpstreamRequest] = []
        self._pieces = pieces
        self._status = status
        self._headers = headers or {"content-type": "application/json"}

    @classmethod
    def json(cls, body: JsonValue, status: int = 200, **headers: str) -> CannedClient:
        return cls(
            json.dumps(body).encode(),
            status=status,
            headers={"content-type": "application/json", **headers},
        )

    @classmethod
    def events(cls, *pieces: bytes) -> CannedClient:
        """A stream that arrives in these pieces."""
        return cls(*pieces, headers={"content-type": "text/event-stream; charset=utf-8"})

    @property
    def last_body(self) -> dict[str, JsonValue]:
        body: dict[str, JsonValue] = json.loads(self.requests[-1].body)
        return body

    @override
    async def _open(self, request: UpstreamRequest, connect_timeout: float) -> RawResponse:
        self.requests.append(request)
        return RawResponse(
            status=self._status, headers=self._headers, body=_each(self._pieces), close=_nothing
        )

    @override
    async def aclose(self) -> None:
        pass


async def _each(pieces: Sequence[bytes]) -> AsyncGenerator[bytes]:
    for piece in pieces:
        yield piece


async def _nothing() -> None:
    pass


def adapter[Adapter: ProviderAdapter](
    kind: type[Adapter], client: UpstreamClient, **settings: str
) -> Adapter:
    """An adapter for an account with the credential `secret`."""
    endpoint = Endpoint(
        name="p",
        base_url="https://host/v1",
        credential=settings.get("credential", "secret") or None,
        organization=settings.get("organization"),
        api_version=settings.get("api_version"),
    )
    return kind(endpoint, client, ManualClock(NOW))


def chat_request(*messages: JsonValue, **fields: JsonValue) -> ChatCompletionRequest:
    """A request with these messages, or with a short one from the user."""
    said: list[JsonValue] = list(messages) or [{"role": "user", "content": "hello"}]
    return ChatCompletionRequest.model_validate({"model": "alias", "messages": said, **fields})


@dataclass(slots=True)
class Streamed:
    """What came out of a stream."""

    parts: list[StreamPart] = field(default_factory=list)

    @property
    def chunks(self) -> list[JsonValue]:
        events = SSEDecoder().feed(b"".join(part.data for part in self.parts))
        return [json.loads(event.data) for event in events]

    @property
    def usage(self) -> CompletionUsage | None:
        return next((part.usage for part in reversed(self.parts) if part.usage), None)


async def streamed(
    adapter: ProviderAdapter,
    request: ChatCompletionRequest,
    into: Streamed | None = None,
    deployment: Deployment = DEPLOYMENT,
) -> Streamed:
    """Read a whole stream. If it fails, what came before that is in `into`."""
    result = into or Streamed()
    async with adapter.stream(request, deployment, size=0) as parts:
        async for part in parts:
            result.parts.append(part)
    return result
