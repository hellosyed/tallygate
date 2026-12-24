"""What every generated model shares."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Annotated

from pydantic import (
    BaseModel,
    ConfigDict,
    JsonValue,
    PlainSerializer,
    PlainValidator,
    WithJsonSchema,
)
from pydantic.alias_generators import to_camel

from tallygate.core.money import Money

type JsonObject = dict[str, JsonValue]


class ApiModel(BaseModel):
    """Fields in snake case in Python and in camel case on the wire.

    A misspelt field is an error, not dropped. Answers are read with `extra="ignore"`
    instead, because they may gain fields in later versions.
    """

    model_config = ConfigDict(
        alias_generator=to_camel,
        validate_by_name=True,
        validate_by_alias=True,
        serialize_by_alias=True,
        extra="forbid",
    )


_USD_TEXT = re.compile(r"[0-9]{1,10}(\.[0-9]{1,6})?")


def _read_usd(value: object) -> Money:
    if isinstance(value, Money):
        return value
    if isinstance(value, str) and _USD_TEXT.fullmatch(value):
        return Money.from_usd(Decimal(value))
    if isinstance(value, Decimal | int) and not isinstance(value, bool):
        return Money.from_usd(value)
    raise ValueError('expected US dollars as Money, an int, a Decimal or a string such as "0.15"')


def _write_usd(value: Money) -> str:
    # `usd` always has six decimal places, so only zeros after the point are stripped.
    return f"{value.usd:f}".rstrip("0").rstrip(".")


type Usd = Annotated[
    Money,
    PlainValidator(_read_usd),
    PlainSerializer(_write_usd, return_type=str),
    WithJsonSchema({"type": "string"}),
]
"""An amount in US dollars: a `Money`, sent as a string so that no float is involved."""
