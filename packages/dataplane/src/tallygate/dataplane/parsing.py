"""Turns request bodies into models, and mistakes in them into errors a caller can act on."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from pydantic import JsonValue, ValidationError
from pydantic_core import from_json

from tallygate.core.errors import InvalidRequestError
from tallygate.dataplane.crowding import refuse_crowds

if TYPE_CHECKING:
    from pydantic_core import ErrorDetails

    from tallygate.core.openai.base import WireModel

# Only these texts and Pydantic's own for the types in _SAFE are shown. Others can quote the
# input, which may be a prompt.
_EXPECTED = {
    "string_type": "a string",
    "int_type": "an integer",
    "float_type": "a number",
    "bool_type": "true or false",
    "list_type": "a list",
    "dict_type": "an object",
    "model_type": "an object",
}
_SAFE = {
    "too_short",
    "greater_than_equal",
    "finite_number",
    "literal_error",
}


def parse_request[Model: WireModel](model: type[Model], body: bytes) -> Model:
    refuse_crowds(body)
    try:
        return model.model_validate_json(body)
    except ValidationError as error:
        problem = _explain(error, body)
    raise problem


def _explain(error: ValidationError, body: bytes) -> InvalidRequestError:
    """The most useful of the errors that were found, without quoting the request."""
    details = error.errors(include_url=False, include_input=False)
    if details[0]["type"] == "json_invalid":
        return InvalidRequestError("The request body is not valid JSON.")
    request: JsonValue = from_json(body)
    if not isinstance(request, dict):
        return InvalidRequestError("The request body must be a JSON object.")
    paths = [_path(detail, request) for detail in details]
    # A value that may have several types gives an error for each of them. The one that got
    # furthest is about what the caller meant.
    path = max(paths, key=len)
    same = [detail for detail, other in zip(details, paths, strict=True) if other == path]
    param = "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in path)[1:]
    if not param:
        return InvalidRequestError("The request is not valid.")
    if same[0]["type"] in {"missing", "union_tag_not_found"}:
        return InvalidRequestError(f"Missing required parameter: '{param}'.", param=param)
    return InvalidRequestError(f"Invalid value for '{param}': {_reason(same)}.", param=param)


def _reason(details: list[ErrorDetails]) -> str:
    expected = [_EXPECTED[item["type"]] for item in details if item["type"] in _EXPECTED]
    if expected:
        return f"expected {' or '.join(dict.fromkeys(expected))}"
    detail = details[0]
    if detail["type"] == "union_tag_invalid":
        return f"expected one of {detail['ctx']['expected_tags']}"
    if detail["type"] == "too_long":
        return f"expected at most {detail['ctx']['max_length']} items"
    if detail["type"] in _SAFE:
        return detail["msg"][0].lower() + detail["msg"][1:]
    return "it is not valid"


def _path(detail: ErrorDetails, request: JsonValue) -> list[str | int]:
    """Where the error is, as the caller sees it.

    Pydantic's location also names the union members it tried, such as `user` in
    `messages, 0, user, content`. Following the location through the request shows which parts
    are real: a name that is not in the object it should be in is a union member, unless it is
    the last one of a missing field.
    """
    location = list(detail["loc"])
    if detail["type"] in {"union_tag_invalid", "union_tag_not_found"}:
        discriminator = detail["ctx"]["discriminator"].strip("'")
        location.append(discriminator)
    path: list[str | int] = []
    value = request
    for position, part in enumerate(location):
        is_last = position == len(location) - 1
        if isinstance(part, int):
            if not (isinstance(value, list) and part < len(value)):
                break
            value = value[part]
        elif isinstance(value, dict) and part in value:
            if not re.fullmatch(r"\w{1,64}", part):
                break
            value = value[part]
        elif not (is_last and detail["type"] in {"missing", "union_tag_not_found"}):
            continue
        path.append(part)
    return path
