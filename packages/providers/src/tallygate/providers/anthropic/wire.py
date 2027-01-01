"""What Anthropic sends. Only what the adapter reads is typed; the rest is kept."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import JsonValue, NonNegativeInt, Tag, TypeAdapter

from tallygate.core.openai.base import WireModel, kind_or_other

type Json = dict[str, JsonValue]


class OutputDetails(WireModel):
    thinking_tokens: NonNegativeInt | None = None


class CacheCreation(WireModel):
    ephemeral_1h_input_tokens: NonNegativeInt | None = None


class Usage(WireModel):
    """Unlike OpenAI's, the parts of the prompt do not overlap: the whole is their sum."""

    input_tokens: NonNegativeInt | None = None
    cache_creation_input_tokens: NonNegativeInt | None = None
    cache_creation: CacheCreation | None = None
    """What of that is kept for an hour instead of five minutes."""
    cache_read_input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None
    output_tokens_details: OutputDetails | None = None
    service_tier: str | None = None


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


# Events in a stream


class MessageStartEvent(WireModel):
    type: Literal["message_start"]
    message: MessageStart


class BlockStartEvent(WireModel):
    type: Literal["content_block_start"]
    index: int
    content_block: Block


class TextDelta(WireModel):
    type: Literal["text_delta"]
    text: str


class InputDelta(WireModel):
    type: Literal["input_json_delta"]
    partial_json: str


class ThinkingDelta(WireModel):
    type: Literal["thinking_delta"]
    thinking: str


class SignatureDelta(WireModel):
    type: Literal["signature_delta"]
    signature: str


class OtherDelta(WireModel):
    type: str


type BlockDelta = Annotated[
    Annotated[TextDelta, Tag("text_delta")]
    | Annotated[InputDelta, Tag("input_json_delta")]
    | Annotated[ThinkingDelta, Tag("thinking_delta")]
    | Annotated[SignatureDelta, Tag("signature_delta")]
    | Annotated[OtherDelta, Tag("other")],
    kind_or_other("text_delta", "input_json_delta", "thinking_delta", "signature_delta"),
]


class BlockDeltaEvent(WireModel):
    type: Literal["content_block_delta"]
    index: int
    delta: BlockDelta


class BlockStopEvent(WireModel):
    type: Literal["content_block_stop"]
    index: int


class MessageDelta(WireModel):
    stop_reason: str | None = None
    stop_details: StopDetails | None = None


class MessageDeltaEvent(WireModel):
    type: Literal["message_delta"]
    delta: MessageDelta
    usage: Usage | None = None
    """For the whole message so far, not only what is new."""


class MessageStopEvent(WireModel):
    type: Literal["message_stop"]


class ErrorEvent(WireModel):
    type: Literal["error"]
    error: dict[str, JsonValue]


class OtherEvent(WireModel):
    """`ping`, and events that Anthropic may add at any time."""

    type: str


type Event = Annotated[
    Annotated[MessageStartEvent, Tag("message_start")]
    | Annotated[BlockStartEvent, Tag("content_block_start")]
    | Annotated[BlockDeltaEvent, Tag("content_block_delta")]
    | Annotated[BlockStopEvent, Tag("content_block_stop")]
    | Annotated[MessageDeltaEvent, Tag("message_delta")]
    | Annotated[MessageStopEvent, Tag("message_stop")]
    | Annotated[ErrorEvent, Tag("error")]
    | Annotated[OtherEvent, Tag("other")],
    kind_or_other(
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
        "error",
    ),
]
EVENT: TypeAdapter[Event] = TypeAdapter(Event)


class ModelId(WireModel):
    id: str


class ModelPage(WireModel):
    data: list[ModelId]
