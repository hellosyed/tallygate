"""Turns a conversation in the OpenAI format into one in Anthropic's.

Claude can only use its earlier thinking if everything before it is exactly what it was. So a
message is always written the same way, however the conversation goes on: what is sent for the
first ten messages stays the beginning of what is sent for twelve.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from tallygate.core.errors import InvalidRequestError
from tallygate.core.openai.chat import (
    AssistantMessage,
    DeveloperMessage,
    FunctionMessage,
    ImagePart,
    RefusalPart,
    SystemMessage,
    TextPart,
    ToolMessage,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pydantic import JsonValue

    from tallygate.core.openai.base import WireModel
    from tallygate.core.openai.chat import Content, Message
    from tallygate.providers.anthropic.wire import Json

_DATA_URL = re.compile(r"data:(image/[a-z0-9.+-]+);base64,", re.IGNORECASE)
_NO_SYSTEM_MESSAGES = re.compile(
    r"claude-(3|(opus|sonnet|haiku)-4(?!-8)|sonnet-5(?!-5))", re.IGNORECASE
)
"""The older models that take instructions only at the beginning. Newer ones can all get some in
the middle, so this list does not grow."""


def transcode_messages(messages: Sequence[Message], model: str) -> tuple[list[JsonValue], Json]:
    """Anthropic's messages, and a `system` field if there is anything to put in it."""
    start = 0
    while start < len(messages) and isinstance(messages[start], SystemMessage | DeveloperMessage):
        start += 1
    conversation = _Conversation(may_instruct_later=not _NO_SYSTEM_MESSAGES.search(model))
    for index, message in enumerate(messages):
        where = f"messages[{index}]"
        if isinstance(message, SystemMessage | DeveloperMessage):
            blocks = _content(message.content, where)
            if index < start:
                conversation.system += blocks
            else:
                conversation.instruct(blocks)
        elif isinstance(message, AssistantMessage):
            conversation.assistant(_assistant(message, where))
        elif isinstance(message, ToolMessage):
            raise InvalidRequestError("Claude cannot use tools here yet.", param=f"{where}.role")
        elif isinstance(message, FunctionMessage):
            raise InvalidRequestError(
                "Claude needs tool messages in place of function messages.", param=f"{where}.role"
            )
        else:
            content = message.content
            conversation.user(content if isinstance(content, str) else _content(content, where))
    conversation.end_turn()
    if not conversation.messages:
        raise InvalidRequestError(
            "Claude needs at least one message that is not from the system.", param="messages"
        )
    return conversation.messages, {"system": conversation.system} if conversation.system else {}


class _Conversation:
    def __init__(self, *, may_instruct_later: bool) -> None:
        self.system: list[JsonValue] = []
        self.messages: list[JsonValue] = []
        self._may_instruct_later = may_instruct_later
        self._instructions: list[JsonValue] = []
        """From the system, in the turn that is still going on."""
        self._in_users_turn = False

    def user(self, content: JsonValue) -> None:
        self._in_users_turn = True
        self.messages.append({"role": "user", "content": content})

    def instruct(self, blocks: list[JsonValue]) -> None:
        if self._may_instruct_later:
            self._instructions += blocks
        else:
            self.system += blocks

    def assistant(self, content: JsonValue) -> None:
        self.end_turn()
        if content:
            self.messages.append({"role": "assistant", "content": content})

    def end_turn(self) -> None:
        """Instructions are only allowed at the end of the user's turn."""
        if self._instructions:
            role = "system" if self._in_users_turn else "user"
            self.messages.append({"role": role, "content": self._instructions})
        self._instructions = []
        self._in_users_turn = False


def _content(content: Content, where: str) -> list[JsonValue]:
    """Without empty texts, which Anthropic refuses."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks: list[JsonValue] = []
    for index, part in enumerate(content):
        place = f"{where}.content[{index}]"
        if isinstance(part, TextPart | RefusalPart):
            text = part.text if isinstance(part, TextPart) else part.refusal
            if text:
                blocks.append({"type": "text", "text": text, **cache_control(part)})
        elif isinstance(part, ImagePart):
            source = _image_source(part.image_url.url, f"{place}.image_url.url")
            blocks.append({"type": "image", "source": source, **cache_control(part)})
        else:
            raise InvalidRequestError(
                f"Claude cannot read content of the type '{part.type}'.", param=f"{place}.type"
            )
    return blocks


def cache_control(source: WireModel) -> Json:
    """Where to cache the prompt. Not an OpenAI field, but widely used to say this to Claude."""
    extra = source.__pydantic_extra__
    return {"cache_control": extra["cache_control"]} if "cache_control" in extra else {}


def _image_source(url: str, where: str) -> JsonValue:
    if url.startswith("https://"):
        return {"type": "url", "url": url}
    found = _DATA_URL.match(url)
    if found is None:
        raise InvalidRequestError(
            "An image must be an https URL, or a data URL with an image in base64.", param=where
        )
    return {"type": "base64", "media_type": found[1].lower(), "data": url[found.end() :]}


def _assistant(message: AssistantMessage, where: str) -> list[JsonValue]:
    extra = message.__pydantic_extra__
    if "function_call" in extra and extra["function_call"] is not None:
        raise InvalidRequestError(
            "Claude needs tool_calls in place of function_call.", param=f"{where}.function_call"
        )
    blocks = [] if message.content is None else _content(message.content, where)
    if message.refusal:
        blocks.append({"type": "text", "text": message.refusal})
    if message.tool_calls:
        raise InvalidRequestError("Claude cannot use tools here yet.", param=f"{where}.tool_calls")
    return blocks
