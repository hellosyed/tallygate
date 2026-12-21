"""Tools, and calls to them, in Anthropic's format."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from pydantic_core import from_json

from tallygate.core.errors import InvalidRequestError
from tallygate.core.openai.chat import FunctionTool, FunctionToolCall, NamedToolChoice
from tallygate.providers.anthropic.wire import ToolUseBlock

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pydantic import JsonValue

    from tallygate.core.openai.chat import ChatCompletionRequest, Tool, ToolCall
    from tallygate.providers.anthropic.wire import Block, Json


def tool_fields(request: ChatCompletionRequest) -> Json:
    """`tools` and `tool_choice`."""
    if not request.tools:
        return {}
    fields: Json = {
        "tools": [_tool(tool, f"tools[{index}]") for index, tool in enumerate(request.tools)]
    }
    choice = _choice(request)
    if request.parallel_tool_calls is False and choice.get("type") != "none":
        choice = {"type": "auto", **choice, "disable_parallel_tool_use": True}
    if choice:
        fields["tool_choice"] = choice
    return fields


def _tool(tool: Tool, where: str) -> JsonValue:
    if not isinstance(tool, FunctionTool):
        raise InvalidRequestError(
            f"Claude cannot use tools of the type '{tool.type}' in the OpenAI format.",
            param=f"{where}.type",
        )
    function = tool.function
    translated: Json = {
        "name": function.name,
        "input_schema": {"type": "object", **(function.parameters or {})},
    }
    if function.description:
        translated["description"] = function.description
    if function.strict:
        translated["strict"] = True
    for source in (tool, function):
        if "cache_control" in source.__pydantic_extra__:
            translated["cache_control"] = source.__pydantic_extra__["cache_control"]
    return translated


def _choice(request: ChatCompletionRequest) -> Json:
    choice = request.tool_choice
    if choice is None:
        return {}
    if isinstance(choice, NamedToolChoice):
        return {"type": "tool", "name": choice.function.name}
    known = {"auto": "auto", "none": "none", "required": "any"}
    if isinstance(choice, str) and choice in known:
        return {"type": known[choice]}
    raise InvalidRequestError(
        "The tool choice for Claude can be 'auto', 'none', 'required' or the name of a function.",
        param="tool_choice",
    )


def call_block(call: ToolCall, where: str) -> JsonValue:
    if not isinstance(call, FunctionToolCall):
        raise InvalidRequestError(
            f"Claude cannot read tool calls of the type '{call.type}'.", param=f"{where}.type"
        )
    arguments = _arguments(call)
    if arguments is None:
        raise InvalidRequestError(
            "The arguments of a tool call must be a JSON object.",
            param=f"{where}.function.arguments",
        )
    return {
        "type": "tool_use",
        "id": _call_id(call.id),
        "name": call.function.name,
        "input": arguments,
    }


def result_block(call_id: str, content: list[JsonValue]) -> JsonValue:
    block: Json = {"type": "tool_result", "tool_use_id": _call_id(call_id)}
    if content:
        block["content"] = content
    return block


def same_calls(blocks: Sequence[Block], calls: Sequence[ToolCall]) -> bool:
    """Whether these are the same calls, however their arguments are written."""
    ours = [
        (block.id, block.name, block.input) for block in blocks if isinstance(block, ToolUseBlock)
    ]
    theirs = [
        (call.id, call.function.name, _arguments(call))
        for call in calls
        if isinstance(call, FunctionToolCall)
    ]
    return len(theirs) == len(calls) and ours == theirs


def _arguments(call: FunctionToolCall) -> Json | None:
    text = call.function.arguments
    if not text.strip():
        # What some models write for a tool that needs no arguments.
        return {}
    try:
        arguments: JsonValue = from_json(text, allow_inf_nan=False)
    except ValueError:
        return None
    return arguments if isinstance(arguments, dict) else None


def _call_id(given: str) -> str:
    """Anthropic allows fewer characters than others, whose calls can be in the conversation."""
    return re.sub(r"[^a-zA-Z0-9_-]", "_", given)
