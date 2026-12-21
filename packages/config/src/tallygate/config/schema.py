"""JSON Schema for config documents, for editors and other tools."""

from __future__ import annotations

from typing import override

from pydantic import JsonValue, TypeAdapter
from pydantic.json_schema import GenerateJsonSchema

from tallygate.config.documents import KINDS, AnyDocument

type Schema = dict[str, JsonValue]


class _Generator(GenerateJsonSchema):
    @override
    def field_title_should_be_set(self, schema: object) -> bool:
        # The default titles only repeat the field names, badly: "Maxoutputtokens".
        return False


_DIALECT: Schema = {"$schema": GenerateJsonSchema.schema_dialect}


def json_schemas() -> dict[str, Schema]:
    """One schema for each kind of document, by its name."""
    return {
        kind: _DIALECT | model.model_json_schema(schema_generator=_Generator)
        for kind, model in KINDS.items()
    }


def document_schema() -> Schema:
    """One schema that accepts a document of any kind."""
    adapter: TypeAdapter[AnyDocument] = TypeAdapter(AnyDocument)
    return _DIALECT | adapter.json_schema(schema_generator=_Generator)
