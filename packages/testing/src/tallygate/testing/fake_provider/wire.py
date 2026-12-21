"""What the two wire formats have in common.

The bytes are written by hand here and never with the gateway's own encoder or models.
Otherwise a mistake in shared code would agree with itself.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from pydantic import JsonValue

type Body = dict[str, JsonValue]


class BadRequestError(ValueError):
    """The caller sent something a real provider would refuse."""


@dataclass(frozen=True, slots=True)
class Call:
    """One use of a tool."""

    id: str
    name: str
    arguments: Body


@dataclass(frozen=True, slots=True)
class Answer:
    """What to say, before it is put in a wire format."""

    words: list[str]
    input_tokens: int
    cut_short: bool
    """The output limit was reached."""
    calls: list[Call] = field(default_factory=list)
    thinking: int = 0
    """Tokens spent on thinking, which are part of the output."""

    @property
    def text(self) -> str:
        return "".join(self.words)

    @property
    def output_tokens(self) -> int:
        return len(self.words) + self.thinking


class Wire(Protocol):
    """Writes one answer in one provider's format."""

    def whole(self) -> JsonValue: ...
    def opening(self) -> bytes: ...
    def token(self, text: str) -> bytes: ...
    def closing(self) -> bytes: ...
    def failure(self) -> bytes:
        """The event a provider sends when it breaks during a stream."""
        ...


def dumps(value: JsonValue) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()


def text(body: Body, name: str) -> str:
    value = body.get(name)
    if not isinstance(value, str):
        raise BadRequestError(f"{name} must be a string")
    return value


def messages(body: Body) -> list[JsonValue]:
    value = body.get("messages")
    if not isinstance(value, list) or not value:
        raise BadRequestError("messages must be a list with at least one message")
    return value


def objects(value: JsonValue) -> list[Body]:
    """The objects in a list. Anything else has none."""
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def example(schema: JsonValue) -> JsonValue:
    """Some value that fits a simple JSON schema."""
    if not isinstance(schema, dict):
        return {}
    options, properties = schema.get("enum"), schema.get("properties")
    if isinstance(options, list) and options:
        return options[0]
    if schema.get("type") == "object":
        fields = properties if isinstance(properties, dict) else {}
        return {name: example(field) for name, field in fields.items()}
    simple: Body = {"string": "fake", "integer": 1, "number": 1.5, "boolean": True, "array": []}
    return simple.get(str(schema.get("type")))


def count_words(messages: list[JsonValue]) -> int:
    """The size of the prompt, with one token for each word of text."""
    total = 0
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        parts = content if isinstance(content, list) else [{"text": content}]
        for part in parts:
            words = part.get("text") if isinstance(part, dict) else None
            total += len(words.split()) if isinstance(words, str) else 0
    return total
