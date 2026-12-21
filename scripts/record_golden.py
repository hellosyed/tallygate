"""Record golden files from a provider's live API.

    uv run python scripts/record_golden.py anthropic            every exchange, with real requests
    uv run python scripts/record_golden.py anthropic --only text
    uv run python scripts/record_golden.py anthropic --replay   no requests, see below

The questions come from the files in `packages/testing/golden/exchanges`. To add an exchange, copy
a file, change what is `asked`, and record it.

Real requests need ANTHROPIC_API_KEY or OPENAI_API_KEY and cost money: a few cents for all files
of a provider. This never runs in CI. Read what was recorded before you commit it. Identifiers
are replaced, but only you can see whether an answer says something it should not.

`--replay` keeps the provider's answers and only updates what the adapter makes of them. Use it
after a change to an adapter, and read the difference.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, override

from tallygate.core.clock import SystemClock
from tallygate.providers.adapter import Endpoint
from tallygate.providers.http import RawResponse, UpstreamClient
from tallygate.providers.httpcore_client import HttpcoreClient
from tallygate.providers.registry import adapter_type
from tallygate.providers.sse import SSEDecoder
from tallygate.testing.exchange import FOLDER, Exchange, ask, replay, scrub
from tallygate.testing.golden import GoldenFile

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from pydantic import JsonValue

    from tallygate.providers.http import UpstreamRequest

GOLDEN = Path(__file__).parents[1] / "packages" / "testing" / "golden" / FOLDER
NOT_RECORDED = {
    # Nobody can ask for a refusal with a harmless question.
    "refusal",
    # Its signature is made up, and a real one belongs to one conversation. `just live` covers it.
    "thinking-tool-results",
}
KEYS = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}


class Recorder(UpstreamClient):
    """Keeps the body of the last response. Headers name the account, so they are not kept."""

    def __init__(self) -> None:
        self._client = HttpcoreClient()
        self.body = b""

    @override
    async def _open(self, request: UpstreamRequest, connect_timeout: float) -> RawResponse:
        raw = await self._client._open(request, connect_timeout)
        self.body = b""
        return RawResponse(
            status=raw.status, headers=raw.headers, body=self._keep(raw.body), close=raw.close
        )

    async def _keep(self, body: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        async for piece in body:
            self.body += piece
            yield piece

    @override
    async def aclose(self) -> None:
        await self._client.aclose()


async def record(provider: str, key: str, exchange: Exchange) -> Exchange:
    kind = adapter_type(provider)
    assert kind.default_base_url is not None
    recorder = Recorder()
    endpoint = Endpoint(name=provider, base_url=kind.default_base_url, credential=key)
    try:
        await ask(kind(endpoint, recorder, SystemClock()), exchange)
    finally:
        await recorder.aclose()
    received: JsonValue
    if exchange.asked.get("stream"):
        events = SSEDecoder().feed(recorder.body)
        received = [json.loads(event.data) for event in events if event.data != b"[DONE]"]
    else:
        received = json.loads(recorder.body)
    # What the caller gets is worked out again, so that it has the replaced identifiers too.
    clean = {**exchange.model_dump(), "received": scrub(received)}
    return await replay(provider, Exchange.model_validate(clean))


async def main() -> None:
    parser = argparse.ArgumentParser(description="Record golden files from a live API.")
    parser.add_argument("provider", choices=KEYS)
    parser.add_argument("--only", help="the name of one file")
    parser.add_argument("--replay", action="store_true", help="make no requests")
    options = parser.parse_args()
    key = os.environ.get(KEYS[options.provider], "")
    if not key and not options.replay:
        sys.exit(f"{KEYS[options.provider]} is not set")
    for path in sorted((GOLDEN / options.provider).glob(f"{options.only or '*'}.json")):
        if path.stem in NOT_RECORDED and not options.replay:
            continue
        file = GoldenFile.model_validate_json(path.read_bytes())
        exchange = Exchange.model_validate(file.body)
        if options.replay:
            changes: dict[str, object] = {"body": await replay(options.provider, exchange)}
        else:
            today = f"{datetime.now(UTC):%Y-%m-%d}"
            changes = {
                "body": await record(options.provider, key, exchange),
                "synthetic": False,
                "source": f"recorded from the live API on {today}",
            }
        text = file.model_copy(update=changes).model_dump_json(indent=2)
        if key and key in text:
            sys.exit(f"{path.name} would contain the key, so it was not written")
        path.write_text(text + "\n")
        sys.stdout.write(f"{path.relative_to(GOLDEN)}\n")


if __name__ == "__main__":
    asyncio.run(main())
