"""Refuses requests that are made of too many small parts, before anything reads them.

The JSON parser does not let go of Python's global lock between fields, so a few megabytes of
tiny messages would hold up every other request in the process. This has to be noticed without
parsing. Names cannot help: unknown fields are parsed as well, and `"\\u0072ole"` is another way
to write `"role"`. So this counts the characters that every list, object and field needs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tallygate.core.errors import InvalidRequestError
from tallygate.core.openai.chat import MAX_MESSAGES

if TYPE_CHECKING:
    from collections.abc import Iterator

MAX_PARTS = 15_000
"""Fields, objects and lists. A tool call with its result has 16, and a tool often 20 to 100."""

MAX_ITEMS = 200_000
"""Values in lists, such as the tokens of an embedding request, which cost much less.

Both limits are for a request that has nothing else. One with half of the parts may have half of
the items. They were chosen by measuring: see ADR 0013.
"""

_WINDOW = 64 * 1024
"""Bytes to look at in one go. Between two windows, other threads get a turn."""


def refuse_crowds(body: bytes) -> None:
    """Raise if there are too many parts in a request body, which may be any bytes at all."""
    parts = items = 0
    for piece in outside_strings(body):
        parts += piece.count(b":") + piece.count(b"{") + piece.count(b"[")
        items += piece.count(b",")
        if parts * MAX_ITEMS + items * MAX_PARTS > MAX_PARTS * MAX_ITEMS:
            raise InvalidRequestError(
                f"The request has too many parts. It may have {MAX_MESSAGES} messages, and in "
                f"total {MAX_PARTS} fields, objects and lists, or {MAX_ITEMS} items in lists, or "
                "half of each."
            )


def outside_strings(body: bytes, window: int = _WINDOW) -> Iterator[bytes]:
    """The body without what is inside its strings, piece by piece."""
    start = 0
    inside = False
    while start < len(body):
        piece = body[start : start + window]
        backslashes = len(piece) - len(piece.rstrip(b"\\"))
        if backslashes % 2 and start + len(piece) < len(body):
            # Keep it together with the character that it escapes.
            piece = piece[:-1]
        start += len(piece)
        if inside and b'"' not in piece:
            # Part of an image or a long text. This is the fastest way past it.
            continue
        split = piece.replace(b"\\\\", b"").replace(b'\\"', b"").split(b'"')
        yield b"".join(split[inside::2])
        # An odd number of quotes makes an even number of pieces.
        inside ^= len(split) % 2 == 0
