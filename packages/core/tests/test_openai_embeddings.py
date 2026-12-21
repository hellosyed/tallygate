from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from tallygate.core.money import TokenCounts
from tallygate.core.openai.embeddings import EmbeddingRequest, EmbeddingUsage
from tallygate.core.openai.models import Model, ModelList

if TYPE_CHECKING:
    from pydantic import JsonValue


def request(**fields: JsonValue) -> EmbeddingRequest:
    return EmbeddingRequest.model_validate_json(json.dumps({"model": "m", **fields}))


@pytest.mark.parametrize("value", ["one", ["one", "two"], [1, 2, 3], [[1, 2], [3]]], ids=str)
def test_every_form_of_input_is_accepted(value: JsonValue) -> None:
    assert request(input=value).input == value


@pytest.mark.parametrize("value", [None, 5, ["one", 2], [1.5], {"text": "one"}], ids=str)
def test_other_input_is_refused(value: JsonValue) -> None:
    with pytest.raises(ValidationError):
        request(input=value)


def test_impossible_dimensions_are_refused() -> None:
    with pytest.raises(ValidationError):
        request(input="one", dimensions=0)


def test_embeddings_only_use_input_tokens() -> None:
    usage = EmbeddingUsage(prompt_tokens=8, total_tokens=8)
    assert usage.token_counts() == TokenCounts(uncached_input=8)


def test_a_model_list_can_be_built_without_optional_fields() -> None:
    """The gateway lists its aliases this way."""
    alias = Model(id="chat-default", object="model", created=0, owned_by="tallygate")
    assert ModelList(object="list", data=[alias]).data[0].shutdown_date is None
