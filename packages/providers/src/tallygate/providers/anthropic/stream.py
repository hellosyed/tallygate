"""Turns Anthropic's events into OpenAI's chunks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pydantic_core import from_json, to_json

from tallygate.core.errors import ErrorClass, UpstreamError
from tallygate.providers.adapter import StreamPart
from tallygate.providers.anthropic.messages import ECHO
from tallygate.providers.anthropic.response import (
    finish_reason,
    has_thinking,
    openai_usage,
    refusal,
    service_tier,
)
from tallygate.providers.anthropic.wire import (
    EVENT,
    BlockDeltaEvent,
    BlockStartEvent,
    BlockStopEvent,
    ErrorEvent,
    InputDelta,
    MessageDeltaEvent,
    MessageStartEvent,
    MessageStopEvent,
    SignatureDelta,
    TextBlock,
    TextDelta,
    ThinkingBlock,
    ThinkingDelta,
    ToolUseBlock,
    Usage,
)
from tallygate.providers.http_adapter import ProviderFailedError

if TYPE_CHECKING:
    from pydantic import JsonValue

    from tallygate.providers.anthropic.wire import Block, Json, MessageDelta
    from tallygate.providers.sse import ServerSentEvent


@dataclass(slots=True)
class _Block:
    start: Block
    tool: int = 0
    """Which tool call this is. OpenAI counts only those, Anthropic counts all blocks."""
    pieces: list[str] = field(default_factory=list)
    """Of the text, the arguments or the thinking."""
    signature: list[str] = field(default_factory=list)

    def whole(self) -> Json:
        """The block as it would have been without streaming."""
        block = self.start.model_dump(exclude_unset=True)
        text = "".join(self.pieces)
        if isinstance(self.start, TextBlock):
            block["text"] += text
        elif isinstance(self.start, ThinkingBlock):
            block["thinking"] += text
            if self.signature:
                block["signature"] = "".join(self.signature)
        elif isinstance(self.start, ToolUseBlock) and text:
            block["input"] = from_json(text)
        return block


class AnthropicStreamReader:
    def __init__(self, created: int, *, show_usage: bool) -> None:
        self._created = created
        self._show_usage = show_usage
        self._envelope: tuple[bytes, bytes] | None = None
        """What is around the choice in every chunk."""
        self._usage: Json = {}
        self._end: MessageDelta | None = None
        self._blocks: dict[int, _Block] = {}
        self._tools = 0
        self.is_done = False

    @property
    def may_end(self) -> bool:
        return False

    def read(self, event: ServerSentEvent) -> StreamPart | None:
        said = EVENT.validate_json(event.data)
        if isinstance(said, BlockDeltaEvent):
            return self._delta(said)
        if isinstance(said, MessageStartEvent):
            self._count(said.message.usage)
            head = {
                "id": said.message.id,
                "object": "chat.completion.chunk",
                "created": self._created,
                "model": said.message.model,
            }
            self._envelope = (b"data: " + to_json(head)[:-1] + b',"choices":[', b"]}\n\n")
            return self._part({"role": "assistant", "content": ""}, has_content=False)
        if isinstance(said, BlockStartEvent):
            return self._start(said)
        if isinstance(said, BlockStopEvent):
            block = self._blocks.get(said.index)
            if block and isinstance(block.start, ToolUseBlock) and not block.pieces:
                return self._arguments(block, to_json(block.start.input).decode())
        elif isinstance(said, MessageDeltaEvent):
            self._end = said.delta
            if said.usage is not None:
                self._count(said.usage)
        elif isinstance(said, MessageStopEvent):
            return self._stop()
        elif isinstance(said, ErrorEvent):
            raise ProviderFailedError(500, said.error)
        return None

    def _count(self, usage: Usage) -> None:
        """Later reports are for the whole message, but may leave out what has not changed."""
        self._usage |= usage.model_dump(exclude_none=True)

    def _start(self, event: BlockStartEvent) -> StreamPart | None:
        block = _Block(event.content_block)
        self._blocks[event.index] = block
        if isinstance(block.start, TextBlock) and block.start.text:
            return self._part({"content": block.start.text})
        if isinstance(block.start, ToolUseBlock):
            block.tool = self._tools
            self._tools += 1
            call: Json = {
                "index": block.tool,
                "id": block.start.id,
                "type": "function",
                "function": {"name": block.start.name, "arguments": ""},
            }
            return self._part({"tool_calls": [call]})
        return None

    def _delta(self, event: BlockDeltaEvent) -> StreamPart | None:
        block, delta = self._blocks.get(event.index), event.delta
        if block is None:
            raise UpstreamError(ErrorClass.SERVER_ERROR, "The provider's stream is out of order.")
        if isinstance(delta, TextDelta):
            block.pieces.append(delta.text)
            return self._part({"content": delta.text}) if delta.text else None
        if isinstance(delta, InputDelta):
            if not delta.partial_json:
                return None
            block.pieces.append(delta.partial_json)
            return self._arguments(block, delta.partial_json)
        if isinstance(delta, ThinkingDelta):
            block.pieces.append(delta.thinking)
        elif isinstance(delta, SignatureDelta):
            block.signature.append(delta.signature)
        return None

    def _arguments(self, block: _Block, piece: str) -> StreamPart:
        return self._part({"tool_calls": [{"index": block.tool, "function": {"arguments": piece}}]})

    def _stop(self) -> StreamPart:
        self.is_done = True
        if self._end is None or self._end.stop_reason is None:
            raise UpstreamError(ErrorClass.SERVER_ERROR, "The provider's answer ended too early.")
        delta: Json = {}
        declined = refusal(self._end.stop_reason, self._end.stop_details)
        if declined:
            delta["refusal"] = declined
        echo = self._echo()
        if echo:
            delta[ECHO] = echo
        last = self._part(delta, finish=finish_reason(self._end.stop_reason))
        reported = Usage.model_validate(self._usage)
        usage = openai_usage(reported)
        data = last.data
        if self._show_usage:
            head, _ = self._frame()
            shown = usage.model_dump(exclude_unset=True)
            data += head + b'],"usage":' + to_json(shown) + b"}\n\n"
        return StreamPart(
            data=data, has_content=True, usage=usage, service_tier=service_tier(reported)
        )

    def _echo(self) -> list[JsonValue]:
        """The whole content, if it has thinking that the caller should send back."""
        blocks = [block for _, block in sorted(self._blocks.items())]
        if not has_thinking([block.start for block in blocks]):
            return []
        try:
            return [block.whole() for block in blocks]
        except ValueError:
            # The answer was cut off in the middle of a tool call.
            return []

    def _part(
        self, delta: JsonValue, *, finish: str | None = None, has_content: bool = True
    ) -> StreamPart:
        head, tail = self._frame()
        choice = to_json({"index": 0, "delta": delta, "finish_reason": finish})
        return StreamPart(data=head + choice + tail, has_content=has_content)

    def _frame(self) -> tuple[bytes, bytes]:
        if self._envelope is None:
            raise UpstreamError(ErrorClass.SERVER_ERROR, "The provider's stream is out of order.")
        return self._envelope
