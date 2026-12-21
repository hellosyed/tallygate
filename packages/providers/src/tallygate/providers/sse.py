"""Server-sent events: the format of every provider's stream, and of ours.

Follows the parsing rules of the WHATWG HTML standard, section 9.2.6. `id` and `retry` are
ignored, because no provider lets a client resume a stream.
"""

from __future__ import annotations

from dataclasses import dataclass

DONE = b"data: [DONE]\n\n"
"""How OpenAI ends a stream."""

DEFAULT_MAX_EVENT_BYTES = 16 * 1024 * 1024
_SIMPLE_BYTES = 64 * 1024


@dataclass(frozen=True, slots=True)
class ServerSentEvent:
    data: bytes
    """Not decoded, because it goes straight to a JSON parser."""
    event: str | None = None


class EventTooLargeError(ValueError):
    """The server sent more than the limit without ending an event."""


class SSEDecoder:
    """Turns pieces of a stream into events. It does not matter where the stream was cut."""

    def __init__(self, max_event_bytes: int = DEFAULT_MAX_EVENT_BYTES) -> None:
        self._max_event_bytes = max_event_bytes
        self._size = 0
        """Bytes held for the event that is being read."""
        self._line: list[bytes] = []
        """Pieces of a line whose end has not arrived."""
        self._after_cr = False
        """The last byte was a CR. An LF now would belong to the same line end."""
        self._at_start = True
        self._data: list[bytes] = []
        self._event: str | None = None

    def feed(self, piece: bytes) -> list[ServerSentEvent]:
        """Add bytes. Returns the events that they complete."""
        if not piece:
            return []
        if self._after_cr:
            self._after_cr = False
            piece = piece.removeprefix(b"\n")
        if not self._size and len(piece) <= min(_SIMPLE_BYTES, self._max_event_bytes):
            whole = _whole_events(piece)
            if whole is not None:
                self._at_start = False
                return whole
        events: list[ServerSentEvent] = []
        # On bytes, this splits at CR, LF and CRLF only, exactly as the standard does.
        for part in piece.splitlines(keepends=True):
            self._size += len(part)
            line = part.rstrip(b"\r\n")
            if len(line) == len(part):
                self._line.append(part)
                self._check_size()
                break
            if self._line:
                line = b"".join([*self._line, line])
                self._line.clear()
            if line:
                self._read_line(line)
                self._check_size()
            else:
                if self._data:
                    events.append(ServerSentEvent(b"\n".join(self._data), self._event))
                    self._data.clear()
                self._event = None
                self._size = 0
        self._after_cr = piece.endswith(b"\r")
        return events

    def _read_line(self, line: bytes) -> None:
        if self._at_start:
            self._at_start = False
            line = line.removeprefix(b"\xef\xbb\xbf")
        name, _, value = line.partition(b":")
        if name == b"data":
            self._data.append(value.removeprefix(b" "))
        elif name == b"event":
            self._event = value.removeprefix(b" ").decode(errors="replace") or None

    def _check_size(self) -> None:
        if self._size > self._max_event_bytes:
            raise EventTooLargeError(f"an event is larger than {self._max_event_bytes} bytes")


def _whole_events(piece: bytes) -> list[ServerSentEvent] | None:
    """The events in a piece that has nothing else, or None if it is not that simple.

    Providers send nearly every event like this, and looking at each line takes longer.
    """
    if not piece.endswith(b"\n\n") or b"\r" in piece:
        return None
    events = []
    for block in piece[:-2].split(b"\n\n"):
        name = None
        data = block
        if block.startswith(b"event: "):
            first, _, data = block.partition(b"\n")
            name = first[7:].decode(errors="replace") or None
        if not data.startswith(b"data: ") or b"\n" in data:
            return None
        events.append(ServerSentEvent(data[6:], name))
    return events


def encode(data: bytes, event: str | None = None) -> bytes:
    """One event, ready to send."""
    name = b"" if event is None else b"event: " + event.encode() + b"\n"
    return name + b"data: " + data.replace(b"\n", b"\ndata: ") + b"\n\n"
