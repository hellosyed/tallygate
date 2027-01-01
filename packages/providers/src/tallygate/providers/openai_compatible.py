"""Servers that speak almost the OpenAI format.

An answer that is correct is passed on as it is. Only one that is not goes through the repairs
here, so a server without quirks costs nothing extra. For a server with other quirks, override
the hooks: `_repair_answer`, `_repair_chunk`, `_message` and `param_support`.

Checked on 2026-12-21 against the sources of vLLM and Ollama.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, override

from pydantic import JsonValue, ValidationError
from pydantic_core import from_json, to_json

from tallygate.core.openai.chat import DeveloperMessage, SystemMessage
from tallygate.providers.openai import OpenAIAdapter, OpenAIStreamReader, wants_usage
from tallygate.providers.param_support import (
    FORCED_TOOL_CHOICE,
    Handling,
    ParamSupport,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from tallygate.core.openai.chat import ChatCompletionChunk, ChatCompletionRequest, Message
    from tallygate.providers.adapter import Answer

type Json = dict[str, JsonValue]


class OpenAICompatibleAdapter(OpenAIAdapter):
    default_base_url: ClassVar[str | None] = None
    output_limit_params: ClassVar[tuple[str, ...]] = ("max_tokens", "max_completion_tokens")
    """Older servers know only the first."""

    @override
    def _message(self, message: Message) -> Message:
        """Only OpenAI's newer models know the `developer` role. It means the same as `system`."""
        if isinstance(message, DeveloperMessage):
            fields = message.model_dump(exclude_unset=True)
            return SystemMessage.model_validate({**fields, "role": "system"})
        return super()._message(message)

    @override
    def _decode(self, body: bytes) -> Answer:
        try:
            return super()._decode(body)
        except ValidationError:
            answer: JsonValue = from_json(body)
            if not isinstance(answer, dict) or not answer.get("choices"):
                raise
        self._repair_answer(answer)
        return super()._decode(to_json(answer))

    def _repair_answer(self, answer: Json) -> None:
        """Fill in what is missing, in place."""
        self._repair_common(answer, "chat.completion")
        for index, choice in enumerate(_objects(answer.get("choices"))):
            choice.setdefault("index", index)
            message = choice.get("message")
            if not isinstance(message, dict):
                continue
            message.setdefault("role", "assistant")
            calls = _objects(message.get("tool_calls"))
            for number, call in enumerate(calls):
                call.setdefault("id", f"call_{number}")
                call.setdefault("type", "function")
                _write_arguments(call)
            if choice.get("finish_reason") is None:
                choice["finish_reason"] = "tool_calls" if calls else "stop"

    def _repair_chunk(self, chunk: Json) -> None:
        """Fill in what is missing, in place."""
        self._repair_common(chunk, "chat.completion.chunk")
        chunk.setdefault("choices", [])
        for index, choice in enumerate(_objects(chunk["choices"])):
            choice.setdefault("index", index)
            delta = choice.setdefault("delta", {})
            if isinstance(delta, dict):
                for number, call in enumerate(_objects(delta.get("tool_calls"))):
                    call.setdefault("index", number)
                    _write_arguments(call)

    def _repair_common(self, answer: Json, kind: str) -> None:
        answer["object"] = kind
        answer.setdefault("id", "chatcmpl-unknown")
        answer.setdefault("created", int(self._clock.now().timestamp()))
        answer.setdefault("model", "unknown")
        usage = answer.get("usage")
        if usage is None:
            return
        counts = (
            (usage.get("prompt_tokens"), usage.get("completion_tokens"))
            if isinstance(usage, dict)
            else ()
        )
        if all(isinstance(count, int) for count in counts) and isinstance(usage, dict):
            usage.setdefault(
                "total_tokens", sum(count for count in counts if isinstance(count, int))
            )
        else:
            # Half a report would look like an answer that cost less than it did.
            answer["usage"] = None

    @override
    def _reader(self, request: ChatCompletionRequest) -> OpenAIStreamReader:
        return CompatibleStreamReader(self._repair_chunk, show_usage=wants_usage(request))


class CompatibleStreamReader(OpenAIStreamReader):
    """Also accepts streams that end without `[DONE]`, once there is a finish reason."""

    def __init__(self, repair: Callable[[Json], None], *, show_usage: bool) -> None:
        super().__init__(show_usage=show_usage)
        self._repair = repair
        self._needs_repair = False
        self._has_finished = False

    @property
    @override
    def may_end(self) -> bool:
        return self._has_finished

    @override
    def _chunk(self, data: bytes) -> tuple[ChatCompletionChunk, bytes]:
        try:
            chunk, data = super()._chunk(data)
        except ValidationError:
            broken: JsonValue = from_json(data)
            if not isinstance(broken, dict) or not ("choices" in broken or "usage" in broken):
                raise
            self._repair(broken)
            self._needs_repair = True
            chunk, data = super()._chunk(to_json(broken))
        self._has_finished |= any(choice.finish_reason for choice in chunk.choices)
        return chunk, data

    @override
    def _is_ordinary(self, data: bytes) -> bool:
        """Tool calls are where these servers differ most, so they are always read."""
        return not self._needs_repair and b'"tool_calls"' not in data and super()._is_ordinary(data)


class VLLMAdapter(OpenAICompatibleAdapter):
    """vLLM ignores `user` without a word."""

    param_support: ClassVar[ParamSupport] = ParamSupport({"user": Handling.DROP})


class OllamaAdapter(OpenAICompatibleAdapter):
    """Ollama ignores what it does not know, which would be a surprise for some of these."""

    default_base_url: ClassVar[str | None] = "http://localhost:11434/v1"
    param_support: ClassVar[ParamSupport] = ParamSupport(
        {
            "n": Handling.REJECT,
            FORCED_TOOL_CHOICE: Handling.REJECT,
            "tool_choice": Handling.REJECT,
            "parallel_tool_calls": Handling.DROP,
            "logit_bias": Handling.DROP,
            "user": Handling.DROP,
        }
    )


def _objects(value: JsonValue) -> list[Json]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _write_arguments(call: Json) -> None:
    """Some servers send the arguments as an object instead of as text."""
    function = call.get("function")
    if isinstance(function, dict) and isinstance(function.get("arguments"), dict):
        function["arguments"] = to_json(function["arguments"]).decode()
