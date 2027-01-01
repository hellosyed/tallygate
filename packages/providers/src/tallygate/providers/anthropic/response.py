"""Turns Anthropic's answers into OpenAI's."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic_core import to_json

from tallygate.core.errors import ErrorClass, UpstreamError
from tallygate.core.openai.chat import CompletionUsage
from tallygate.providers.adapter import Answer
from tallygate.providers.anthropic.messages import ECHO
from tallygate.providers.anthropic.wire import (
    Message,
    RedactedThinkingBlock,
    TextBlock,
    ThinkingBlock,
    ToolUseBlock,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from tallygate.providers.anthropic.wire import Block, Json, StopDetails, Usage

_FINISH_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
}


def decode_message(body: bytes, created: int) -> Answer:
    message = Message.model_validate_json(body)
    text = "".join(block.text for block in message.content if isinstance(block, TextBlock))
    said: Json = {
        "role": "assistant",
        "content": text or None,
        "refusal": refusal(message.stop_reason, message.stop_details),
    }
    calls = [block for block in message.content if isinstance(block, ToolUseBlock)]
    if calls:
        said["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": to_json(call.input).decode()},
            }
            for call in calls
        ]
    if has_thinking(message.content):
        said[ECHO] = [block.model_dump(exclude_unset=True) for block in message.content]
    usage = openai_usage(message.usage)
    answer: Json = {
        "id": message.id,
        "object": "chat.completion",
        "created": created,
        "model": message.model,
        "choices": [
            {
                "index": 0,
                "message": said,
                "logprobs": None,
                "finish_reason": finish_reason(message.stop_reason),
            }
        ],
        "usage": usage.model_dump(exclude_unset=True),
    }
    return Answer(body=to_json(answer), usage=usage, service_tier=service_tier(message.usage))


def finish_reason(stop_reason: str | None) -> str:
    if stop_reason == "pause_turn":
        # Only tools that run at Anthropic cause this, and the gateway does not offer them.
        raise UpstreamError(ErrorClass.SERVER_ERROR, "The provider stopped before it was done.")
    # A reason that is not known yet still means that the answer is over.
    return _FINISH_REASONS.get(stop_reason or "", "stop")


def refusal(stop_reason: str | None, details: StopDetails | None) -> str | None:
    if stop_reason != "refusal":
        return None
    explanation = details.explanation if details else None
    return explanation or "Claude declined to answer this."


def has_thinking(blocks: Sequence[Block]) -> bool:
    return any(isinstance(block, ThinkingBlock | RedactedThinkingBlock) for block in blocks)


def service_tier(usage: Usage) -> str | None:
    """Anthropic calls its ordinary prices `standard`."""
    return None if usage.service_tier == "standard" else usage.service_tier


def openai_usage(usage: Usage) -> CompletionUsage:
    read = usage.cache_read_input_tokens or 0
    written = usage.cache_creation_input_tokens or 0
    prompt = (usage.input_tokens or 0) + read + written
    kept = (usage.cache_creation and usage.cache_creation.ephemeral_1h_input_tokens) or 0
    completion = usage.output_tokens or 0
    thinking = usage.output_tokens_details and usage.output_tokens_details.thinking_tokens
    return CompletionUsage.model_validate(
        {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
            "prompt_tokens_details": {
                "cached_tokens": read,
                "cache_write_tokens": written,
                **({"cache_write_long_tokens": kept} if kept else {}),
            },
            "completion_tokens_details": {"reasoning_tokens": thinking or 0},
        }
    )
