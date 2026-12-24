"""The published JSON Schema and the models must agree about what is valid."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from jsonschema import Draft202012Validator

from tallygate.config.documents import KINDS
from tallygate.config.schema import document_schema, json_schemas

from .test_documents import EXAMPLES, REFUSED

if TYPE_CHECKING:
    from pydantic import JsonValue

# JSON Schema cannot express these, or not in a way that gives a readable error.
ONLY_THE_MODELS_CATCH = {
    "address that is not ASCII",
    "address that is a file",
    "address with a bad port",
    "address with a password",
    "address with a query",
    "address with a long part",
    "address with an empty part",
    "address without a host",
    "backoff that starts above its maximum",
    "chat without an output limit",
    "compatible provider without an address",
    "credential in a header",
    "leaving out a message",
    "parameter that is always sent",
    "parameter with a strange name",
    "rate limit with two routes",
    "rate limit without a limit",
    "route with a target twice",
    "service tier named default",
    "time zone that is a path",
    "timeout longer than the total",
    "unknown time zone",
}


def is_valid(raw: dict[str, JsonValue]) -> bool:
    kind = raw["kind"]
    assert isinstance(kind, str)
    alone = Draft202012Validator(json_schemas()[kind]).is_valid(raw)
    together = Draft202012Validator(document_schema()).is_valid(raw)
    assert alone == together
    return alone


def test_every_kind_has_a_schema_that_is_itself_valid() -> None:
    assert list(json_schemas()) == list(KINDS)
    for schema in [*json_schemas().values(), document_schema()]:
        assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        Draft202012Validator.check_schema(schema)


@pytest.mark.parametrize("raw", EXAMPLES, ids=lambda raw: raw["kind"])
def test_examples_match_their_schema(raw: dict[str, JsonValue]) -> None:
    assert is_valid(raw)


def test_the_schema_catches_all_but_a_known_list_of_mistakes() -> None:
    assert {name for name, raw in REFUSED.items() if is_valid(raw)} == ONLY_THE_MODELS_CATCH


def test_money_defaults_are_written_as_dollars() -> None:
    text = json.dumps(json_schemas()["Deployment"])
    assert "micros" not in text
    assert '"default": "0"' in text
