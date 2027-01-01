"""What the gateway needs from a provider, whatever format the provider speaks.

Requests come in as OpenAI models and answers go out as OpenAI JSON. Everything that is
different about a provider stays inside its adapter. Other packages can add adapters: see
`registry`.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar

from tallygate.core.errors import ErrorClass, InvalidRequestError
from tallygate.providers.param_support import ParamSupport

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping
    from contextlib import AbstractAsyncContextManager

    from pydantic import JsonValue

    from tallygate.core.clock import Clock
    from tallygate.core.openai.chat import ChatCompletionRequest, CompletionUsage
    from tallygate.core.openai.embeddings import EmbeddingRequest, EmbeddingUsage
    from tallygate.providers.http import Timeouts, UpstreamClient


@dataclass(frozen=True, slots=True, kw_only=True)
class Endpoint:
    """One provider account."""

    name: str
    """For logs."""
    base_url: str
    """Without a slash at the end."""
    credential: str | None = field(default=None, repr=False)
    organization: str | None = None
    api_version: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    """Added to every request."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Deployment:
    """One model at a provider, and how to call it."""

    model: str
    """What the provider calls it."""
    timeouts: Timeouts
    max_output_tokens: int | None = None
    """The most tokens an answer can have. Used if a provider needs a limit and the caller sent
    none."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Answer:
    body: bytes
    """JSON in the OpenAI format."""
    usage: CompletionUsage | EmbeddingUsage | None = None
    service_tier: str | None = None
    """What the provider charged for, if it says. `None` for its ordinary prices."""


@dataclass(frozen=True, slots=True, kw_only=True)
class StreamPart:
    """Part of a streamed answer: the events that arrived together."""

    data: bytes
    """Complete server-sent events in the OpenAI format, ready to send. The `[DONE]` at the end
    is not included."""
    has_content: bool = False
    """There is something in it for the caller to read, not only a role or a usage report."""
    usage: CompletionUsage | None = None
    """The tokens of the whole answer. Providers send them close to the end."""
    service_tier: str | None = None
    """Comes with the usage."""


class ProviderAdapter(ABC):
    """Calls one provider account. Every failure is a `GatewayError`.

    `size` is roughly how large the request is, in bytes. Work that depends on it leaves the
    event loop when it is large.
    """

    default_base_url: ClassVar[str | None] = None
    """Where to send requests if the configuration does not say."""
    param_support: ClassVar[ParamSupport] = ParamSupport()
    """What to do with parameters that the provider does not take. A deployment can override it.
    The gateway applies it before it calls the adapter."""
    output_limit_params: ClassVar[tuple[str, ...]] = ("max_completion_tokens", "max_tokens")
    """Parameters that limit an answer, the preferred one first. The gateway sets one when it has
    to know how long an answer can get."""

    def __init__(self, endpoint: Endpoint, client: UpstreamClient, clock: Clock) -> None:
        self._endpoint = endpoint
        self._client = client
        self._clock = clock

    @abstractmethod
    async def chat(
        self, request: ChatCompletionRequest, deployment: Deployment, *, size: int
    ) -> Answer:
        """The whole answer at once."""

    @abstractmethod
    def stream(
        self, request: ChatCompletionRequest, deployment: Deployment, *, size: int
    ) -> AbstractAsyncContextManager[AsyncIterator[StreamPart]]:
        """The answer as it is made. Leaving the block early cancels the request.

        A stream that ends without an error is complete. If the provider breaks off, iterating
        raises an error.
        """

    async def embed(
        self, request: EmbeddingRequest, deployment: Deployment, *, size: int
    ) -> Answer:
        del request, deployment, size
        raise InvalidRequestError("This provider has no embeddings.", param="model")

    @abstractmethod
    async def list_models(self, timeouts: Timeouts) -> list[str]:
        """What the provider calls the models that this account can use."""

    @abstractmethod
    def classify_error(self, status: int, detail: Mapping[str, JsonValue]) -> ErrorClass:
        """What an error response means. `detail` is the provider's error object, or empty."""
