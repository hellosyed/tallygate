"""Server-sent events, as the WHATWG standard defines them."""

from __future__ import annotations

from itertools import pairwise

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tallygate.providers.sse import (
    DONE,
    EventTooLargeError,
    ServerSentEvent,
    SSEDecoder,
    encode,
)


def decode(*pieces: bytes) -> list[ServerSentEvent]:
    decoder = SSEDecoder()
    return [event for piece in pieces for event in decoder.feed(piece)]


def cut(data: bytes, places: list[int]) -> list[bytes]:
    edges = [0, *sorted(place % (len(data) + 1) for place in places), len(data)]
    return [data[start:end] for start, end in pairwise(edges)]


# Streams made of the bytes that matter to a parser, so that odd ones turn up often.
streams = st.lists(
    st.sampled_from(
        [b"data", b"event", b"id", b"retry", b":", b" ", b"\n", b"\r", b"\r\n", b"x", b"\xc3\xa9"]
    ),
    max_size=60,
).map(b"".join)


@given(stream=streams, places=st.lists(st.integers(min_value=0), max_size=12))
def test_any_chunking_gives_the_same_events(stream: bytes, places: list[int]) -> None:
    assert decode(*cut(stream, places)) == decode(stream)


@given(stream=streams)
def test_one_byte_at_a_time_gives_the_same_events(stream: bytes) -> None:
    assert decode(*(bytes([byte]) for byte in stream)) == decode(stream)


@given(
    events=st.lists(
        st.tuples(
            st.text().map(lambda text: text.replace("\r", "").encode()),
            st.none() | st.from_regex(r"\A[a-z_.]+\Z"),
        )
    ),
    places=st.lists(st.integers(min_value=0), max_size=12),
)
def test_what_is_encoded_can_be_decoded(
    events: list[tuple[bytes, str | None]], places: list[int]
) -> None:
    stream = b"".join(encode(data, name) for data, name in events)
    assert decode(*cut(stream, places)) == [ServerSentEvent(data, name) for data, name in events]


lines = st.sampled_from(
    [b"data: a", b"data: {}", b"data:b", b"data", b"event: ping", b"event: ", b": x", b"id: 1", b""]
)
ends = st.sampled_from([b"\n", b"\n", b"\n\n", b"\n\n", b"\r\n"])


@given(pieces=st.lists(st.lists(st.tuples(lines, ends).map(b"".join), max_size=5).map(b"".join)))
def test_the_short_way_gives_the_same_events(pieces: list[bytes]) -> None:
    """Pieces with only whole events are not read line by line. Single bytes always are."""
    stream = b"".join(pieces)
    assert decode(*pieces) == decode(*(bytes([byte]) for byte in stream))


@pytest.mark.parametrize(
    ("stream", "expected"),
    [
        pytest.param(b"data: a\n\n", [ServerSentEvent(b"a")], id="plain"),
        pytest.param(b"data:a\n\n", [ServerSentEvent(b"a")], id="no space"),
        pytest.param(b"data:  a\n\n", [ServerSentEvent(b" a")], id="only one space is dropped"),
        pytest.param(b"data: a\r\n\r\n", [ServerSentEvent(b"a")], id="CRLF"),
        pytest.param(b"data: a\r\r", [ServerSentEvent(b"a")], id="CR"),
        pytest.param(b"data: a\ndata: b\n\n", [ServerSentEvent(b"a\nb")], id="two data lines"),
        pytest.param(b"data\n\n", [ServerSentEvent(b"")], id="a field without a colon"),
        pytest.param(b"event: ping\ndata: a\n\n", [ServerSentEvent(b"a", "ping")], id="named"),
        pytest.param(
            b"event: ping\ndata: a\n\ndata: b\n\n",
            [ServerSentEvent(b"a", "ping"), ServerSentEvent(b"b")],
            id="a name is for one event",
        ),
        pytest.param(b"event: ping\n\n", [], id="no data, no event"),
        pytest.param(b": keep-alive\n\ndata: a\n\n", [ServerSentEvent(b"a")], id="comment"),
        pytest.param(b"id: 1\nretry: 5\ndata: a\n\n", [ServerSentEvent(b"a")], id="id and retry"),
        pytest.param(b"\xef\xbb\xbfdata: a\n\n", [ServerSentEvent(b"a")], id="byte order mark"),
        pytest.param(b"data: a\n", [], id="an event that is cut off is dropped"),
        pytest.param(b"data: a\n\ndata: b", [ServerSentEvent(b"a")], id="cut off after one"),
    ],
)
def test_the_standard(stream: bytes, expected: list[ServerSentEvent]) -> None:
    assert decode(stream) == expected
    assert decode(*(bytes([byte]) for byte in stream)) == expected


def test_a_line_end_split_between_chunks_is_one_line_end() -> None:
    assert decode(b"data: a\r", b"\ndata: b\r", b"\n\r", b"\n") == [ServerSentEvent(b"a\nb")]
    assert decode(b"data: a\r", b"", b"\ndata: b\n\n") == [ServerSentEvent(b"a\nb")]


def test_events_are_available_as_soon_as_they_are_complete() -> None:
    decoder = SSEDecoder()
    assert decoder.feed(b"data: a\n") == []
    assert decoder.feed(b"\nda") == [ServerSentEvent(b"a")]


@pytest.mark.parametrize("piece", [b"x" * 40, b"data: x\n" * 5])
def test_an_event_that_never_ends_does_not_fill_the_memory(piece: bytes) -> None:
    decoder = SSEDecoder(max_event_bytes=100)
    pieces = iter([piece] * 20)
    with pytest.raises(EventTooLargeError):
        all(decoder.feed(piece) == [] for piece in pieces)
    assert len(list(pieces)) > 10


def test_the_limit_is_per_event_and_not_for_the_whole_stream() -> None:
    decoder = SSEDecoder(max_event_bytes=100)
    assert len([event for _ in range(50) for event in decoder.feed(b"data: 1234567890\n\n")]) == 50
    assert len(decoder.feed(b"data: 1234567890\n\n" * 50)) == 50


def test_encoding() -> None:
    assert encode(b'{"a":1}') == b'data: {"a":1}\n\n'
    assert encode(b"a\nb", "note") == b"event: note\ndata: a\ndata: b\n\n"
    assert encode(b"[DONE]") == DONE
