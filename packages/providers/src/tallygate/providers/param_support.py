"""What happens to request parameters that a model does not take. The reasons are in ADR 0009."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from tallygate.core.errors import InvalidRequestError
from tallygate.core.openai.base import without
from tallygate.core.openai.chat import AssistantMessage, NamedToolChoice

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pydantic import JsonValue

    from tallygate.core.openai.chat import ChatCompletionRequest


class Handling(StrEnum):
    ALLOW = "allow"
    """Send it. If the provider does not take it after all, the caller gets that error."""
    DROP = "drop"
    """Leave it out and say so in the response."""
    REJECT = "reject"
    """Refuse the request."""


FORCED_TOOL_CHOICE = "forced_tool_choice"
"""Not a parameter but a use of `tool_choice`: `required`, or the name of a function."""
PREFILL = "prefill"
"""Not a parameter either: a last message from the assistant, for the model to continue."""

_REQUIRED = {"model", "messages", "stream", "stream_options"}
_MEANS_NOTHING: Mapping[str, JsonValue] = {
    "n": 1,
    "logprobs": False,
    "store": False,
    "parallel_tool_calls": True,
    "tool_choice": "auto",
    "frequency_penalty": 0,
    "presence_penalty": 0,
    "modalities": ["text"],
}
"""Some clients send every parameter with its default. Leaving out one of these changes nothing,
so there is nothing to refuse or to report."""


@dataclass(frozen=True, slots=True)
class ParamSupport:
    handling: Mapping[str, Handling] = field(default_factory=dict)
    """By the name of the parameter in an OpenAI request, or one of the two names above."""
    others: Handling = Handling.ALLOW
    """For parameters that are not listed."""

    def override(self, handling: Mapping[str, Handling]) -> ParamSupport:
        return ParamSupport({**self.handling, **handling}, self.others)

    def of(self, name: str) -> Handling:
        return self.handling.get(name, self.others)


def apply_support(
    request: ChatCompletionRequest, support: ParamSupport
) -> tuple[ChatCompletionRequest, list[str]]:
    """The request as the model takes it, and the names of the parameters that were left out."""
    if support.handling.get(PREFILL) is Handling.REJECT and isinstance(
        request.messages[-1], AssistantMessage
    ):
        raise InvalidRequestError(
            "This model does not continue a message from the assistant. The last message must be "
            "from the user or a tool.",
            param="messages",
        )
    dropped = []
    unwanted = set()
    decided = set(_REQUIRED)
    if _is_forced(request):
        how = support.handling.get(FORCED_TOOL_CHOICE)
        if how is Handling.REJECT:
            raise InvalidRequestError(
                "This model cannot be forced to call a tool. Use 'auto' and ask for the call in "
                "the prompt.",
                param="tool_choice",
            )
        if how is Handling.DROP:
            unwanted.add("tool_choice")
            dropped.append(FORCED_TOOL_CHOICE)
        if how is not None:
            decided.add("tool_choice")
    for name in request.model_fields_set - decided:
        how = support.of(name)
        if how is Handling.ALLOW:
            continue
        # Not `getattr` for both: a caller may send a field that is called `copy`.
        extra = request.__pydantic_extra__
        value: JsonValue = extra[name] if name in extra else getattr(request, name)
        unwanted.add(name)
        if value is None or (name in _MEANS_NOTHING and value == _MEANS_NOTHING[name]):
            continue
        if how is Handling.REJECT:
            raise InvalidRequestError(f"This model does not support '{name}'.", param=name)
        dropped.append(name)
    return (without(request, unwanted) if unwanted else request), sorted(dropped)


def _is_forced(request: ChatCompletionRequest) -> bool:
    return request.tool_choice == "required" or isinstance(request.tool_choice, NamedToolChoice)
