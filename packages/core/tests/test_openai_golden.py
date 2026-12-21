"""Every golden file must survive being read and written, with and without extra fields."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tallygate.core.openai.base import WireModel, to_json
from tallygate.core.openai.chat import ChatCompletion, ChatCompletionChunk, ChatCompletionRequest
from tallygate.core.openai.embeddings import EmbeddingRequest, EmbeddingResponse
from tallygate.core.openai.models import Model, ModelList
from tallygate.testing.golden import GoldenFile, canonical, golden_files

if TYPE_CHECKING:
    from pydantic import JsonValue

MODELS: dict[str, type[WireModel]] = {
    model.__name__: model
    for model in (
        ChatCompletionRequest,
        ChatCompletion,
        ChatCompletionChunk,
        EmbeddingRequest,
        EmbeddingResponse,
        ModelList,
        Model,
    )
}
FILES = golden_files("openai")

json_values = st.recursive(
    st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(),
    lambda children: (
        st.lists(children, max_size=3) | st.dictionaries(st.text(), children, max_size=3)
    ),
    max_leaves=5,
)


def round_trip(model: str, body: JsonValue) -> bytes:
    return to_json(MODELS[model].model_validate_json(json.dumps(body)))


def with_unknown_fields(value: JsonValue, extra: JsonValue) -> JsonValue:
    """The same document with one more field in every object, however deep."""
    if isinstance(value, dict):
        grown = {key: with_unknown_fields(item, extra) for key, item in value.items()}
        return {**grown, "x_unknown": extra}
    if isinstance(value, list):
        return [with_unknown_fields(item, extra) for item in value]
    return value


def test_there_are_files_for_every_model() -> None:
    assert {file.model for file in FILES.values()} == set(MODELS)


def test_nothing_here_claims_to_be_recorded() -> None:
    """These are all from the documentation. `exchanges` is for recorded files."""
    assert all(file.synthetic for file in FILES.values())


@pytest.mark.parametrize("file", FILES.values(), ids=FILES.keys())
def test_golden_files_round_trip(file: GoldenFile) -> None:
    assert canonical(round_trip(file.model, file.body)) == canonical(file.body)


@pytest.mark.parametrize("file", FILES.values(), ids=FILES.keys())
def test_unknown_fields_survive_at_every_level(file: GoldenFile) -> None:
    grown = with_unknown_fields(file.body, {"nested": [1, 1.0, None, "é"]})
    assert grown != file.body
    assert canonical(round_trip(file.model, grown)) == canonical(grown)


@given(extra=json_values)
def test_any_json_value_survives(extra: JsonValue) -> None:
    grown = with_unknown_fields(FILES["chat-tool-loop-request"].body, extra)
    assert canonical(round_trip("ChatCompletionRequest", grown)) == canonical(grown)
