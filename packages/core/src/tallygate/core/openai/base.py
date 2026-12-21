"""The rules every OpenAI wire model follows."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Discriminator, Field, JsonValue


class WireModel(BaseModel):
    """Part of an OpenAI request or response.

    A model never changes what it was given:

    - Fields it does not know are kept, at every level.
    - Values are not converted. `"5"` is an error where a number belongs, not a 5.
    - `to_json` writes only the fields that were set. An optional field defaults to `None`,
      which means absent. Setting it to `None` writes `null`.

    So a field that must always be sent has no default, even when only one value is possible.
    """

    model_config = ConfigDict(
        extra="allow",
        frozen=True,
        strict=True,
        allow_inf_nan=False,
        # NaN is not JSON, but some clients send it. In an unknown field it goes on as it came,
        # for the provider to refuse. The default would quietly turn it into null.
        ser_json_inf_nan="constants",
    )

    __pydantic_extra__: dict[str, JsonValue] = Field(init=False)


def to_json(model: WireModel) -> bytes:
    """Encode a model for the wire. The only correct way to serialise a `WireModel`."""
    return model.model_dump_json(by_alias=True, exclude_unset=True).encode()


type Number = int | float
"""A JSON number that is written back the way it came: `1` stays `1`, not `1.0`."""


def kind_or_other(*known: str) -> Discriminator:
    """Pick a union member by the `type` field, or the one tagged `other` if it is unknown.

    A known type with a wrong shape is still an error, because the choice is made first.
    """

    def tag(value: object) -> str:
        kind = value.get("type") if isinstance(value, dict) else getattr(value, "type", None)
        return kind if isinstance(kind, str) and kind in known else "other"

    return Discriminator(tag)
