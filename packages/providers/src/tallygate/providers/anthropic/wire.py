"""What Anthropic sends. Only what the adapter reads is typed; the rest is kept."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import JsonValue, NonNegativeInt, Tag

from tallygate.core.openai.base import WireModel, kind_or_other

type Json = dict[str, JsonValue]


class OutputDetails(WireModel):
    thinking_tokens: NonNegativeInt | None = None


class Usage(WireModel):
    """Unlike OpenAI's, the parts of the prompt do not overlap: the whole is their sum."""

    input_tokens: NonNegativeInt | None = None
    cache_creation_input_tokens: NonNegativeInt | None = None
    cache_read_input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None
    output_tokens_details: OutputDetails | None = None


class TextBlock(WireModel):
    type: Literal["text"]
    text: str


class ToolUseBlock(WireModel):
    type: Literal["tool_use"]
    id: str
    name: str
    input: dict[str, JsonValue]


class ThinkingBlock(WireModel):
    """The text is often empty. The signature is what the model needs to go on."""

    type: Literal["thinking"]
    thinking: str
    signature: str | None = None


class RedactedThinkingBlock(WireModel):
    type: Literal["redacted_thinking"]


class OtherBlock(WireModel):
    type: str


type Block = Annotated[
    Annotated[TextBlock, Tag("text")]
    | Annotated[ToolUseBlock, Tag("tool_use")]
    | Annotated[ThinkingBlock, Tag("thinking")]
    | Annotated[RedactedThinkingBlock, Tag("redacted_thinking")]
    | Annotated[OtherBlock, Tag("other")],
    kind_or_other("text", "tool_use", "thinking", "redacted_thinking"),
]


class StopDetails(WireModel):
    explanation: str | None = None


class MessageStart(WireModel):
    """The message before it has any content."""

    id: str
    model: str
    usage: Usage


class Message(MessageStart):
    content: list[Block]
    stop_reason: str | None
    stop_details: StopDetails | None = None


class ModelId(WireModel):
    id: str


class ModelPage(WireModel):
    data: list[ModelId]
