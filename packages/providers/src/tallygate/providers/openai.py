"""OpenAI's own API. Requests and answers have the right format already."""

from __future__ import annotations

from json import JSONDecoder
from typing import TYPE_CHECKING, ClassVar, override

from tallygate.core.errors import ErrorClass
from tallygate.core.openai.base import to_json, without
from tallygate.core.openai.chat import (
    AssistantMessage,
    ChatCompletion,
    ChatCompletionChunk,
    StreamOptions,
)
from tallygate.core.openai.embeddings import EmbeddingUsage
from tallygate.core.openai.models import ModelList
from tallygate.providers.adapter import Answer, StreamPart
from tallygate.providers.http_adapter import (
    HttpAdapter,
    ProviderFailedError,
    class_of_status,
    error_detail,
)
from tallygate.providers.offload import offload
from tallygate.providers.sse import encode

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pydantic import JsonValue

    from tallygate.core.openai.chat import ChatCompletionRequest, Message
    from tallygate.core.openai.embeddings import EmbeddingRequest
    from tallygate.providers.adapter import Deployment
    from tallygate.providers.http import Timeouts
    from tallygate.providers.sse import ServerSentEvent

_JSON = JSONDecoder()
_MAX_USAGE_BYTES = 2000
_CODES = {
    "context_length_exceeded": ErrorClass.CONTEXT_LENGTH,
    "content_filter": ErrorClass.CONTENT_FILTERED,
}


class OpenAIAdapter(HttpAdapter):
    default_base_url: ClassVar[str | None] = "https://api.openai.com/v1"
    chat_path: ClassVar[str] = "/chat/completions"

    @override
    async def embed(
        self, request: EmbeddingRequest, deployment: Deployment, *, size: int
    ) -> Answer:
        """Returns the provider's JSON as it is. Decoding a large batch of vectors and encoding
        it again takes long enough to hold up every other request."""
        body = await offload(
            lambda: to_json(request.model_copy(update={"model": deployment.model})), size=size
        )
        answer = await self._send("POST", "/embeddings", deployment.timeouts, body)
        return Answer(body=answer, usage=embedding_usage(answer))

    @override
    async def list_models(self, timeouts: Timeouts) -> list[str]:
        answer = await self._send("GET", "/models", timeouts)
        models = await self._understand(
            lambda: ModelList.model_validate_json(answer), size=len(answer)
        )
        return [model.id for model in models.data]

    @override
    def classify_error(self, status: int, detail: Mapping[str, JsonValue]) -> ErrorClass:
        code = detail.get("code")
        known = _CODES.get(code) if isinstance(code, str) else None
        return known or class_of_status(status)

    @override
    def _headers(self) -> dict[str, str]:
        headers = {}
        if self._endpoint.credential is not None:
            headers["Authorization"] = f"Bearer {self._endpoint.credential}"
        if self._endpoint.organization is not None:
            headers["OpenAI-Organization"] = self._endpoint.organization
        return headers

    @override
    def _encode(
        self, request: ChatCompletionRequest, deployment: Deployment, *, stream: bool
    ) -> bytes:
        update: dict[str, object] = {
            "model": deployment.model,
            "messages": [self._message(message) for message in request.messages],
        }
        if stream:
            # The gateway has to know what every answer costs, whether or not the caller does.
            options = request.stream_options or StreamOptions()
            update["stream_options"] = options.model_copy(update={"include_usage": True})
        return to_json(request.model_copy(update=update))

    def _message(self, message: Message) -> Message:
        """Without what other adapters added for themselves. OpenAI refuses unknown fields."""
        if (
            isinstance(message, AssistantMessage)
            and "anthropic_content" in message.model_fields_set
        ):
            return without(message, ["anthropic_content"])
        return message

    @override
    def _decode(self, body: bytes) -> Answer:
        answer = ChatCompletion.model_validate_json(body)
        return Answer(body=body, usage=answer.usage, service_tier=answer.service_tier)

    @override
    def _reader(self, request: ChatCompletionRequest) -> OpenAIStreamReader:
        return OpenAIStreamReader(show_usage=wants_usage(request))


class OpenAIStreamReader:
    def __init__(self, *, show_usage: bool) -> None:
        self._show_usage = show_usage
        self._may_skip = False
        """The provider has sent content in the right format, so it knows how to."""
        self.is_done = False

    @property
    def may_end(self) -> bool:
        """A stream without `[DONE]` was cut short."""
        return False

    def read(self, event: ServerSentEvent) -> StreamPart | None:
        if event.data == b"[DONE]":
            self.is_done = True
            return None
        if self._may_skip and self._is_ordinary(event.data):
            return StreamPart(data=encode(event.data), has_content=True)
        chunk, data = self._chunk(event.data)
        if chunk.usage is not None and not chunk.choices and not self._show_usage:
            # The gateway asked for this one, not the caller.
            return StreamPart(data=b"", usage=chunk.usage, service_tier=chunk.service_tier)
        shows = has_content(chunk)
        self._may_skip = self._may_skip or shows
        return StreamPart(
            data=encode(data),
            has_content=shows,
            usage=chunk.usage,
            service_tier=chunk.service_tier,
        )

    def _is_ordinary(self, data: bytes) -> bool:
        """Whether this chunk has only content, so that it can be passed on without reading it.

        In JSON, a quote inside a text has a backslash before it. So these names, with both
        quotes, can only be names. When in doubt the answer is no, and the chunk is read.
        """
        return (
            data.startswith(b'{"')
            and data.endswith(b"}")
            and b'"error"' not in data
            and data.count(b'"usage"') == data.count(b'"usage":null')
            and 0 < data.count(b'"finish_reason":') == data.count(b'"finish_reason":null')
        )

    def _chunk(self, data: bytes) -> tuple[ChatCompletionChunk, bytes]:
        """The chunk, and the JSON to send to the caller."""
        raise_reported_error(data)
        return ChatCompletionChunk.model_validate_json(data), data


def raise_reported_error(data: bytes) -> None:
    """The status was already sent as 200. Some servers put the real one here."""
    if b'"error"' in data and (detail := error_detail(data)):
        code = detail.get("code")
        raise ProviderFailedError(code if isinstance(code, int) else 500, detail)


def has_content(chunk: ChatCompletionChunk) -> bool:
    """Providers often send the role at once, long before they know whether they can answer."""
    return any(
        choice.finish_reason or any(value for name, value in choice.delta if name != "role")
        for choice in chunk.choices
    )


def embedding_usage(answer: bytes) -> EmbeddingUsage | None:
    """The usage report, found without reading the vectors, which can be megabytes.

    Nothing else in such an answer has this name in quotes: the vectors are numbers or base64.
    """
    start = answer.find(b"{", answer.rfind(b'"usage"'))
    try:
        report, _ = _JSON.raw_decode(answer[start : start + _MAX_USAGE_BYTES].decode())
        return EmbeddingUsage.model_validate(report)
    except ValueError:
        return None


def wants_usage(request: ChatCompletionRequest) -> bool:
    return request.stream_options is not None and request.stream_options.include_usage is True
