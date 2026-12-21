"""The instructions a request can carry, such as `latency=300ms,fail=429@0.1`."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable


class ScriptError(ValueError):
    """The script has a mistake. A typo must not turn into a request that simply works."""


@dataclass(frozen=True, slots=True)
class Failure:
    status: int
    probability: float = 1.0


@dataclass(frozen=True, slots=True)
class Script:
    """What to do with one request. Token counts are output tokens, and one word is a token."""

    latency: timedelta = timedelta(0)
    """Before anything is sent back."""
    ttft: timedelta = timedelta(0)
    """In a stream, from its start to the first token."""
    gap: timedelta = timedelta(0)
    """In a stream, between two tokens."""
    tokens: int = 10
    tools: int = 0
    """Call this many of the tools in the request, unless it ends with the results of tools."""
    thinking: int = 0
    """Think for this many tokens first. Only in the Anthropic format."""
    fail: Failure | None = None
    """Answer with this HTTP status."""
    retry_after: timedelta | None = None
    """Sent with a failure."""
    stall_after: int | None = None
    """Go silent after this many tokens, and keep the connection open."""
    drop_after: int | None = None
    """Close the connection after this many tokens."""
    error_after: int | None = None
    """Send an error event after this many tokens."""


def _duration(text: str) -> timedelta:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(ms|s)", text)
    if match is None:
        raise ValueError("expected a time such as 300ms or 1.5s")
    unit = timedelta(milliseconds=1) if match[2] == "ms" else timedelta(seconds=1)
    return float(match[1]) * unit


def _count(text: str) -> int:
    if not re.fullmatch(r"\d{1,6}", text):
        raise ValueError("expected a whole number")
    return int(text)


def _failure(text: str) -> Failure:
    match = re.fullmatch(r"([45]\d\d)(?:@(0(?:\.\d+)?|1(?:\.0+)?))?", text)
    if match is None:
        raise ValueError("expected an error status, and optionally a probability: 429@0.1")
    return Failure(int(match[1]), float(match[2] or 1))


_READERS: dict[str, Callable[[str], object]] = {
    "latency": _duration,
    "ttft": _duration,
    "gap": _duration,
    "tokens": _count,
    "tools": _count,
    "thinking": _count,
    "fail": _failure,
    "retry_after": _duration,
    "stall_after": _count,
    "drop_after": _count,
    "error_after": _count,
}


def parse_script(text: str) -> Script:
    """Read `name=value` pairs separated by commas."""
    found: dict[str, object] = {}
    for item in filter(None, text.split(",")):
        name, _, value = item.partition("=")
        if name not in _READERS:
            raise ScriptError(f"{name!r} is not an instruction; use {', '.join(_READERS)}")
        if name in found:
            raise ScriptError(f"{name} is given twice")
        try:
            found[name] = _READERS[name](value)
        except ValueError as error:
            raise ScriptError(f"{name}: {error}") from error
    return Script(**found)  # type: ignore[arg-type]  # Each reader returns its field's type.
