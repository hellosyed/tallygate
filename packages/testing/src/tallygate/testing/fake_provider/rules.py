"""What Anthropic's current models refuse, so that tests notice when the gateway sends it.

Written from the documentation of 2026-12-21 for version 2026-10-21 of the API, with its wording
where it gives any. Older models accept some of this.
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

from tallygate.testing.fake_provider.wire import BadRequestError, Body, messages, objects

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pydantic import JsonValue

_KNOWN = {
    "cache_control",
    "max_tokens",
    "messages",
    "metadata",
    "model",
    "output_config",
    "service_tier",
    "stop_sequences",
    "stream",
    "system",
    "thinking",
    "tool_choice",
    "tools",
}
_SAMPLING = ("temperature", "top_p", "top_k")


def check(body: Body, headers: Mapping[str, str]) -> None:
    if "anthropic-version" not in headers:
        raise BadRequestError("anthropic-version: header is required")
    for name in _SAMPLING:
        if name in body:
            raise BadRequestError(f"{name}: not supported in this version of the API")
    for name in body.keys() - _KNOWN:
        raise BadRequestError(f"{name}: Extra inputs are not permitted")
    if _kind(body.get("tool_choice")) in {"any", "tool"}:
        raise BadRequestError(
            'tool_choice: type "tool" and "any" are not supported for this model.'
        )
    if _kind(body.get("thinking")) == "enabled":
        raise BadRequestError(
            '"thinking.type.enabled" is not supported for this model. Use '
            '"thinking.type.adaptive" and "output_config.effort" to control thinking behavior.'
        )
    _check_order(body)
    _check_tools(body)
    _check_blocks(body)


def signature(body: Body, before: list[JsonValue], index: int) -> str:
    """Of the thinking in message `index`, after the blocks `before` in the same message.

    It depends on everything that the model saw, as the real one does. Changing any of it makes
    the thinking useless.
    """
    seen = [body.get("system"), body.get("tools"), messages(body)[:index], before]
    return hashlib.sha256(json.dumps(seen, sort_keys=True).encode()).hexdigest()


def _kind(value: JsonValue) -> JsonValue:
    return value.get("type") if isinstance(value, dict) else None


def _roles(body: Body) -> list[JsonValue]:
    return [message.get("role") for message in objects(messages(body))]


def _check_order(body: Body) -> None:
    roles = _roles(body)
    if roles[0] != "user":
        raise BadRequestError('messages: first message must use the "user" role')
    for index, role in enumerate(roles):
        if role not in {"user", "assistant", "system"}:
            raise BadRequestError(f"messages.{index}.role: Input should be 'user' or 'assistant'")
        after = roles[index + 1] if index + 1 < len(roles) else None
        if role == "system" and (roles[index - 1] != "user" or after not in {None, "assistant"}):
            raise BadRequestError(f"messages.{index}: a system message must end the user's turn")
    if roles[-1] == "assistant":
        raise BadRequestError(
            "This model does not support assistant message prefill. The conversation must end "
            "with a user message."
        )


def _check_tools(body: Body) -> None:
    """Every call needs its result at once, before anything else from the user."""
    waiting: list[JsonValue] = []
    for index, message in enumerate(objects(messages(body))):
        blocks = objects(message.get("content"))
        if message.get("role") == "assistant":
            waiting = [block.get("id") for block in blocks if block.get("type") == "tool_use"]
            continue
        results = [
            block.get("tool_use_id") for block in blocks if block.get("type") == "tool_result"
        ]
        if sorted(map(str, waiting)) != sorted(map(str, results)):
            raise BadRequestError(
                f"messages.{index}: `tool_use` ids and `tool_result` blocks do not match"
            )
        waiting = []


def _check_blocks(body: Body) -> None:
    for index, message in enumerate(objects(messages(body))):
        blocks = objects(message.get("content"))
        for place, block in enumerate(blocks):
            where = f"messages.{index}.content.{place}"
            if block.get("type") == "text" and not block.get("text"):
                raise BadRequestError(f"{where}: text content blocks must be non-empty")
            if block.get("type") == "thinking" and block.get("signature") != signature(
                body, list(blocks[:place]), index
            ):
                raise BadRequestError(
                    f"{where}: Invalid `signature` in `thinking` block. The block is bound to a "
                    "different conversation."
                )
