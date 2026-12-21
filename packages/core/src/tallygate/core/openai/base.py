"""The rules every OpenAI wire model follows."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, JsonValue


class WireModel(BaseModel):
    """Part of an OpenAI request or response.

    A model never changes what it was given:

    - Fields it does not know are kept, at every level.
    - Values are not converted. `"5"` is an error where a number belongs, not a 5.
    - `to_json` writes only the fields that were set. An optional field defaults to `None`,
      which means absent. Setting it to `None` writes `null`.

    So a field that must always be sent has no default, even when only one value is possible.
    """

    model_config = ConfigDict(extra="allow", frozen=True, strict=True, allow_inf_nan=False)

    __pydantic_extra__: dict[str, JsonValue] = Field(init=False)


def to_json(model: WireModel) -> bytes:
    """Encode a model for the wire. The only correct way to serialise a `WireModel`."""
    return model.model_dump_json(by_alias=True, exclude_unset=True).encode()
