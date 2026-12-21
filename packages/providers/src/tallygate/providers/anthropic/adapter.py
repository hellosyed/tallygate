"""The adapter for Anthropic."""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, override

from pydantic_core import to_json

from tallygate.core.errors import ErrorClass, InvalidRequestError
from tallygate.core.openai.chat import JsonSchemaFormat
from tallygate.providers.anthropic.messages import transcode_messages
from tallygate.providers.anthropic.response import decode_message
from tallygate.providers.anthropic.stream import AnthropicStreamReader
from tallygate.providers.anthropic.tools import tool_fields
from tallygate.providers.anthropic.wire import ModelPage
from tallygate.providers.http_adapter import HttpAdapter, class_of_status
from tallygate.providers.openai import wants_usage
from tallygate.providers.param_support import (
    FORCED_TOOL_CHOICE,
    PREFILL,
    Handling,
    ParamSupport,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pydantic import JsonValue

    from tallygate.core.openai.chat import ChatCompletionRequest
    from tallygate.providers.adapter import Answer, Deployment
    from tallygate.providers.anthropic.wire import Json
    from tallygate.providers.http import Timeouts

API_VERSION = "2026-10-21"

_CLASSES = {
    "invalid_request_error": ErrorClass.BAD_REQUEST,
    "authentication_error": ErrorClass.AUTH_ERROR,
    # The account of the gateway has no money left, which is not the caller's mistake.
    "billing_error": ErrorClass.AUTH_ERROR,
    "permission_error": ErrorClass.AUTH_ERROR,
    "not_found_error": ErrorClass.SERVER_ERROR,
    "conflict_error": ErrorClass.SERVER_ERROR,
    "request_too_large": ErrorClass.BAD_REQUEST,
    "rate_limit_error": ErrorClass.RATE_LIMITED,
    "timeout_error": ErrorClass.TIMEOUT,
    "api_error": ErrorClass.SERVER_ERROR,
    "overloaded_error": ErrorClass.OVERLOADED,
}
_EFFORT = {"none": "low", "minimal": "low"}
"""Claude's lowest level is `low`. The levels above have the same names as OpenAI's."""
_TRANSLATED = {
    "max_tokens",
    "max_completion_tokens",
    "stop",
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "response_format",
    "reasoning_effort",
}
_REJECTED = {
    FORCED_TOOL_CHOICE,
    PREFILL,
    "n",
    "logprobs",
    "top_logprobs",
    "functions",
    "function_call",
    "audio",
    "modalities",
    "web_search_options",
}


class AnthropicAdapter(HttpAdapter):
    default_base_url: ClassVar[str | None] = "https://api.anthropic.com/v1"
    chat_path: ClassVar[str] = "/messages"
    param_support: ClassVar[ParamSupport] = ParamSupport(
        {
            **dict.fromkeys(_TRANSLATED, Handling.ALLOW),
            # Anthropic's own setting for it. Sent as it is.
            "thinking": Handling.ALLOW,
            **dict.fromkeys(_REJECTED, Handling.REJECT),
        },
        others=Handling.DROP,
    )

    @override
    async def list_models(self, timeouts: Timeouts) -> list[str]:
        answer = await self._send("GET", "/models?limit=1000", timeouts)
        page = await self._understand(
            lambda: ModelPage.model_validate_json(answer), size=len(answer)
        )
        return [model.id for model in page.data]

    @override
    def classify_error(self, status: int, detail: Mapping[str, JsonValue]) -> ErrorClass:
        kind, message = detail.get("type"), detail.get("message")
        if isinstance(message, str) and message.lower().startswith("prompt is too long"):
            return ErrorClass.CONTEXT_LENGTH
        known = _CLASSES.get(kind) if isinstance(kind, str) else None
        return known or class_of_status(status)

    @override
    def _headers(self) -> dict[str, str]:
        headers = {"anthropic-version": self._endpoint.api_version or API_VERSION}
        if self._endpoint.credential is not None:
            headers["x-api-key"] = self._endpoint.credential
        return headers

    @override
    def _encode(
        self, request: ChatCompletionRequest, deployment: Deployment, *, stream: bool
    ) -> bytes:
        limit = request.max_completion_tokens or request.max_tokens or deployment.max_output_tokens
        if limit is None:
            raise InvalidRequestError(
                "Claude needs a limit for the answer.", param="max_completion_tokens"
            )
        messages, system = transcode_messages(request.messages, deployment.model)
        body: Json = {
            "model": deployment.model,
            "max_tokens": limit,
            **system,
            "messages": messages,
            **tool_fields(request),
        }
        if request.stop:
            body["stop_sequences"] = (
                [request.stop] if isinstance(request.stop, str) else list(request.stop)
            )
        output = _output_config(request)
        if output:
            body["output_config"] = output
        if stream:
            body["stream"] = True
        for name in ("temperature", "top_p"):
            value: float | None = getattr(request, name)
            if value is not None:
                body[name] = value
        if request.user is not None:
            body["metadata"] = {"user_id": request.user}
        # What is left was allowed for this deployment.
        return to_json({**request.__pydantic_extra__, **body})

    @override
    def _decode(self, body: bytes) -> Answer:
        return decode_message(body, self._created())

    @override
    def _reader(self, request: ChatCompletionRequest) -> AnthropicStreamReader:
        return AnthropicStreamReader(self._created(), show_usage=wants_usage(request))

    def _created(self) -> int:
        return int(self._clock.now().timestamp())


def _output_config(request: ChatCompletionRequest) -> Json:
    config: Json = {}
    effort = request.reasoning_effort
    if effort is not None:
        config["effort"] = _EFFORT.get(effort, effort)
    wanted = request.response_format
    if wanted is None or wanted.type == "text":
        return config
    if not isinstance(wanted, JsonSchemaFormat):
        raise InvalidRequestError(
            f"Claude has no response format '{wanted.type}'. Use 'json_schema'.",
            param="response_format.type",
        )
    schema = wanted.json_schema.schema_
    if schema is None:
        raise InvalidRequestError(
            "Claude needs a schema for this format.", param="response_format.json_schema.schema"
        )
    config["format"] = {"type": "json_schema", "schema": schema}
    return config
