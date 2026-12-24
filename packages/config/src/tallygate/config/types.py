"""The building blocks of config documents. ADR 0008 explains the rules they share."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    GetCoreSchemaHandler,
    GetJsonSchemaHandler,
    PlainSerializer,
    PlainValidator,
    SerializerFunctionWrapHandler,
    WithJsonSchema,
    model_serializer,
    model_validator,
)
from pydantic.alias_generators import to_camel
from pydantic_core import CoreSchema, core_schema

from tallygate.core.money import MAX_USD, Money

if TYPE_CHECKING:
    from pydantic.json_schema import JsonSchemaValue


class ConfigModel(BaseModel):
    """Part of a config document. Unknown fields and wrong types are errors."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        allow_inf_nan=False,
        alias_generator=to_camel,
        serialize_by_alias=True,
        use_attribute_docstrings=True,
    )


type Name = Annotated[
    str, Field(pattern=r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$", min_length=1, max_length=63)
]
"""Lower-case letters, digits, dashes and dots, as Kubernetes allows."""


@dataclass(frozen=True)
class NoDuplicates:
    """Annotates a list whose values must all be different."""

    def __get_pydantic_core_schema__(
        self, source: object, handler: GetCoreSchemaHandler
    ) -> CoreSchema:
        return core_schema.no_info_after_validator_function(self.check, handler(source))

    def __get_pydantic_json_schema__(
        self, schema: CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        return {**handler(schema), "uniqueItems": True}

    @staticmethod
    def check[T](values: list[T]) -> list[T]:
        if any(value in values[:index] for index, value in enumerate(values)):
            raise ValueError("a value is listed twice")
        return values


_USD_TEXT = r"[0-9]{1,10}(\.[0-9]{1,6})?"


def _read_usd(value: object) -> Money:
    if isinstance(value, Money):
        money = value
    elif isinstance(value, str) and re.fullmatch(_USD_TEXT, value):
        money = Money.from_usd(Decimal(value))
    elif type(value) in (int, float):
        # The shortest decimal form of a float is the number that was written: ADR 0008.
        money = Money.from_usd(Decimal(repr(value)))
    else:
        raise ValueError('expected US dollars, such as 2500 or "0.15"')
    if money < Money(0):
        raise ValueError("an amount cannot be negative")
    return money


def _write_usd(value: Money) -> str:
    text = f"{value.usd:f}"
    return text.rstrip("0").rstrip(".")


type Usd = Annotated[
    Money,
    PlainValidator(_read_usd),
    PlainSerializer(_write_usd, return_type=str),
    WithJsonSchema(
        {
            "anyOf": [
                {"type": "number", "minimum": 0, "maximum": MAX_USD},
                {"type": "string", "pattern": f"^{_USD_TEXT}$"},
            ]
        }
    ),
]
"""US dollars with at most six decimal places, as a number or a string."""


class SecretSource(ConfigModel):
    """Where to read a secret. Set exactly one field."""

    model_config = ConfigDict(json_schema_extra={"minProperties": 1, "maxProperties": 1})

    env: Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")] | None = None
    """The name of an environment variable."""
    file: Annotated[str, Field(pattern=r"^/.")] | None = None
    """The absolute path of a file. A newline at its end is ignored."""

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        if (self.env is None) == (self.file is None):
            raise ValueError("set exactly one of env and file")
        return self


class Scope(ConfigModel):
    """What something applies to. Set exactly one field."""

    model_config = ConfigDict(json_schema_extra={"minProperties": 1, "maxProperties": 1})

    org: Literal[True] | None = None
    """`true` for the whole organisation."""
    team: Name | None = None
    """The name of a team."""
    project: Name | None = None
    """The name of a project."""
    route: Name | None = None
    """The name of a route."""
    key: Annotated[str, Field(pattern=r"^[A-Za-z0-9]{8}$")] | None = None
    """The public prefix of a gateway key: the 8 characters after `tg-live-`."""

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        named = [self.org, self.team, self.project, self.route, self.key]
        if sum(value is not None for value in named) != 1:
            raise ValueError("set exactly one of org, team, project, route and key")
        return self

    @model_serializer(mode="wrap")
    def _only_what_is_set(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        """As it is written: `{"team": "search"}`, without the fields that are not set."""
        written = handler(self)
        if not isinstance(written, dict):
            raise TypeError("a scope is written as an object")
        return {name: value for name, value in written.items() if value is not None}


class UnreadableSecretError(ValueError):
    """A secret source is unset, empty or cannot be read. The message holds no secret."""


def read_secret(source: SecretSource) -> str:
    """The text of a secret, from its environment variable or file."""
    if source.env is not None:
        text = os.environ.get(source.env, "")
        place = f"environment variable {source.env}"
    else:
        path = Path(source.file or "")
        place = f"file {path}"
        try:
            text = path.read_text()
        except (OSError, UnicodeDecodeError):
            raise UnreadableSecretError(f"cannot read {place}") from None
    if not text.strip():
        raise UnreadableSecretError(f"{place} is not set or empty")
    return text


def comma_separated(value: object) -> object:
    """For a list setting: `10.0.0.0/8, 192.168.0.0/16` as well as a JSON list."""
    if not isinstance(value, str):
        return value
    text = value.strip()
    if text.startswith("["):
        return json.loads(text)
    return [part.strip() for part in text.split(",") if part.strip()]
