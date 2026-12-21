"""Whole exchanges with a provider: golden files that hold both sides of an adapter.

The body of such a file has four parts:

- `asked`: the OpenAI request from the caller
- `sent`: what the adapter makes of it
- `received`: what the provider answers, a list of events if it streams
- `answered`: what the caller gets, a list of chunks if it streams
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, JsonValue

from tallygate.core.openai.chat import ChatCompletionRequest
from tallygate.providers.adapter import Deployment
from tallygate.providers.param_support import apply_support
from tallygate.providers.registry import adapter_type
from tallygate.providers.sse import encode
from tallygate.testing.upstream import TIMEOUTS, CannedClient, adapter, streamed

if TYPE_CHECKING:
    from tallygate.providers.adapter import ProviderAdapter

FOLDER = "exchanges"
_PRIVATE = {"id", "tool_use_id", "tool_call_id", "request_id", "system_fingerprint", "signature"}
_LEFT_OUT = {"obfuscation"}


class Exchange(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    asked: dict[str, JsonValue]
    sent: dict[str, JsonValue]
    received: dict[str, JsonValue] | list[dict[str, JsonValue]]
    answered: JsonValue


async def replay(provider: str, exchange: Exchange) -> Exchange:
    """The same exchange with what the adapter does today."""
    received = exchange.received
    if isinstance(received, dict):
        client = CannedClient.json(received)
    else:
        events = [
            encode(json.dumps(event).encode(), str(event["type"]) if "type" in event else None)
            for event in received
        ]
        client = CannedClient.events(*events, b"data: [DONE]\n\n")
    answered = await ask(adapter(adapter_type(provider), client), exchange)
    return exchange.model_copy(update={"sent": client.last_body, "answered": answered})


async def ask(adapter: ProviderAdapter, exchange: Exchange) -> JsonValue:
    """Send the request and return what the caller would get."""
    asked, _ = apply_support(
        ChatCompletionRequest.model_validate(exchange.asked), adapter.param_support
    )
    model = str(exchange.sent["model"])
    deployment = Deployment(model=model, timeouts=TIMEOUTS, max_output_tokens=1000)
    if not asked.stream:
        answer = await adapter.chat(asked, deployment, size=0)
        body: JsonValue = json.loads(answer.body)
        return body
    return (await streamed(adapter, asked, deployment=deployment)).chunks


def scrub(value: JsonValue, seen: dict[str, str] | None = None) -> JsonValue:
    """Without identifiers that could lead back to an account or a request.

    The same identifier always gets the same replacement, so calls still match their results.
    """
    seen = {} if seen is None else seen
    if isinstance(value, list):
        return [scrub(item, seen) for item in value]
    if not isinstance(value, dict):
        return value
    clean: dict[str, JsonValue] = {}
    for name, item in value.items():
        if name in _LEFT_OUT:
            continue
        if name in _PRIVATE and isinstance(item, str) and item:
            kind = re.match(r"[a-zA-Z]+(?=[_-])", item) if name != "signature" else None
            prefix = kind[0] if kind else name
            clean[name] = seen.setdefault(item, f"{prefix}_{len(seen) + 1}")
        else:
            clean[name] = scrub(item, seen)
    return clean
