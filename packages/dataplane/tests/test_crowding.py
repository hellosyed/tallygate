"""Requests with too many small parts are refused, however the parts are written."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tallygate.core.errors import InvalidRequestError
from tallygate.dataplane.crowding import MAX_ITEMS, MAX_PARTS, outside_strings, refuse_crowds

if TYPE_CHECKING:
    from pydantic import JsonValue

json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(alphabet='a"\\,:{}[]é\n', max_size=20),
    lambda values: (
        st.lists(values, max_size=5) | st.dictionaries(st.text('ab"\\:', max_size=5), values)
    ),
)


def parts(value: JsonValue) -> tuple[int, int]:
    """Fields, objects and lists, and then commas."""
    if not isinstance(value, dict | list):
        return 0, 0
    inner = [parts(item) for item in (value.values() if isinstance(value, dict) else value)]
    fields = len(value) if isinstance(value, dict) else 0
    commas = max(0, len(value) - 1)
    return 1 + fields + sum(own for own, _ in inner), commas + sum(own for _, own in inner)


@given(value=json_values, window=st.integers(2, 40), escaped=st.booleans())
def test_only_what_is_outside_strings_counts(
    value: JsonValue, window: int, *, escaped: bool
) -> None:
    body = json.dumps(value, ensure_ascii=escaped).encode()
    structure = b"".join(outside_strings(body, window))
    counted = sum(structure.count(character) for character in (b":", b"{", b"["))
    assert (counted, structure.count(b",")) == parts(value)


@given(body=st.binary() | st.text('\\"').map(str.encode), window=st.integers(2, 5))
def test_anything_can_be_checked(body: bytes, window: int) -> None:
    assert len(b"".join(outside_strings(body, window))) <= len(body)
    refuse_crowds(body)


@pytest.mark.parametrize(
    "body",
    [
        b"[" * (MAX_PARTS + 1),
        b"[" + b"{}," * MAX_PARTS + b"{}]",
        b'{"\\u0072ole":1,' * MAX_PARTS,
        b"[" + b"1," * MAX_ITEMS + b"1,1]",
        # Half of both, and a little more.
        b"[" + b"[]," * (MAX_PARTS // 2) + b"1," * (MAX_ITEMS // 2) + b"1]",
    ],
)
def test_crowds_are_refused(body: bytes) -> None:
    with pytest.raises(InvalidRequestError, match="too many parts"):
        refuse_crowds(body)


@pytest.mark.parametrize(
    "body",
    [
        b"{" * MAX_PARTS,
        b"1," * MAX_ITEMS,
        b"[" * (MAX_PARTS // 2) + b"1," * (MAX_ITEMS // 2),
        # Text that looks like code, with quotes in it.
        json.dumps('{"a": [1, 2]}, ' * MAX_ITEMS).encode(),
    ],
)
def test_anything_else_is_not(body: bytes) -> None:
    refuse_crowds(body)
