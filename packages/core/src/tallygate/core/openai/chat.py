"""Chat completions: `POST /v1/chat/completions`.

Checked against the API reference on 2026-12-21. Only what the gateway reads or rewrites
is typed here. Any other field is kept as it is (ADR 0007).
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, JsonValue, NonNegativeInt, SerializeAsAny, Tag

from tallygate.core.money import TokenCounts
from tallygate.core.openai.base import LongList, Number, WireModel, kind_or_other

MAX_MESSAGES = 2_500
"""A limit of the gateway, not of OpenAI: every message takes time to read, and meanwhile
nothing else in the process can run."""

# Content parts


class TextPart(WireModel):
    type: Literal["text"]
    text: str


class ImageUrl(WireModel):
    url: str
    """An `https:` URL, or a `data:` URL that holds the image itself."""
    detail: str | None = None


class ImagePart(WireModel):
    type: Literal["image_url"]
    image_url: ImageUrl


class RefusalPart(WireModel):
    type: Literal["refusal"]
    refusal: str


class OtherPart(WireModel):
    """Audio, files, and whatever else a provider accepts. The gateway cannot look inside."""

    type: str


type ContentPart = Annotated[
    Annotated[TextPart, Tag("text")]
    | Annotated[ImagePart, Tag("image_url")]
    | Annotated[RefusalPart, Tag("refusal")]
    | Annotated[OtherPart, Tag("other")],
    kind_or_other("text", "image_url", "refusal"),
]
type Content = SerializeAsAny[str | LongList[ContentPart]]
"""Written by what it is. Otherwise every list is first tried as a text, which makes writing a
request with many of them take half as long again."""


# Tool calls


class FunctionCall(WireModel):
    name: str
    arguments: str
    """JSON written by the model, so it may not be valid."""


class FunctionToolCall(WireModel):
    id: str
    type: Literal["function"]
    function: FunctionCall


class OtherToolCall(WireModel):
    id: str
    type: str


type ToolCall = Annotated[
    Annotated[FunctionToolCall, Tag("function")] | Annotated[OtherToolCall, Tag("other")],
    kind_or_other("function"),
]


# Messages


class SystemMessage(WireModel):
    role: Literal["system"]
    content: Content
    name: str | None = None


class DeveloperMessage(WireModel):
    """What newer OpenAI models use in place of a system message."""

    role: Literal["developer"]
    content: Content
    name: str | None = None


class UserMessage(WireModel):
    role: Literal["user"]
    content: Content
    name: str | None = None


class AssistantMessage(WireModel):
    role: Literal["assistant"]
    content: Content | None = None
    refusal: str | None = None
    name: str | None = None
    tool_calls: LongList[ToolCall] | None = None


class ToolMessage(WireModel):
    role: Literal["tool"]
    content: Content
    tool_call_id: str


class FunctionMessage(WireModel):
    """The deprecated form of a tool message."""

    role: Literal["function"]
    content: str | None
    name: str


type Message = Annotated[
    SystemMessage
    | DeveloperMessage
    | UserMessage
    | AssistantMessage
    | ToolMessage
    | FunctionMessage,
    Field(discriminator="role"),
]


# Tools


class FunctionDefinition(WireModel):
    name: str
    description: str | None = None
    parameters: dict[str, JsonValue] | None = None
    strict: bool | None = None


class FunctionTool(WireModel):
    type: Literal["function"]
    function: FunctionDefinition


class OtherTool(WireModel):
    type: str


type Tool = Annotated[
    Annotated[FunctionTool, Tag("function")] | Annotated[OtherTool, Tag("other")],
    kind_or_other("function"),
]


class FunctionName(WireModel):
    name: str


class NamedToolChoice(WireModel):
    type: Literal["function"]
    function: FunctionName


class OtherToolChoice(WireModel):
    type: str


type ToolChoice = (
    str
    | Annotated[
        Annotated[NamedToolChoice, Tag("function")] | Annotated[OtherToolChoice, Tag("other")],
        kind_or_other("function"),
    ]
)
"""`none`, `auto`, `required`, or an object that names what may be called."""


# Response format


class JsonSchemaDefinition(WireModel):
    name: str
    description: str | None = None
    schema_: dict[str, JsonValue] | None = Field(default=None, alias="schema")
    strict: bool | None = None


class JsonSchemaFormat(WireModel):
    type: Literal["json_schema"]
    json_schema: JsonSchemaDefinition


class OtherFormat(WireModel):
    """`text` and `json_object`, which have no settings, and formats added by providers."""

    type: str


type ResponseFormat = Annotated[
    Annotated[JsonSchemaFormat, Tag("json_schema")] | Annotated[OtherFormat, Tag("other")],
    kind_or_other("json_schema"),
]


# Request


class StreamOptions(WireModel):
    include_usage: bool | None = None


class ChatCompletionRequest(WireModel):
    model: str
    """For callers this is a route alias. Adapters replace it with the provider's name."""
    messages: Annotated[LongList[Message], Field(min_length=1, max_length=MAX_MESSAGES)]

    stream: bool | None = None
    stream_options: StreamOptions | None = None

    n: Annotated[int, Field(ge=1)] | None = None
    max_tokens: NonNegativeInt | None = None
    """Deprecated by OpenAI in favour of `max_completion_tokens`, but still widely sent."""
    max_completion_tokens: NonNegativeInt | None = None
    stop: str | list[str] | None = None
    temperature: Number | None = None
    top_p: Number | None = None
    reasoning_effort: str | None = None

    tools: LongList[Tool] | None = None
    tool_choice: ToolChoice | None = None
    parallel_tool_calls: bool | None = None
    response_format: ResponseFormat | None = None

    user: str | None = None


# Response


class PromptTokensDetails(WireModel):
    cached_tokens: NonNegativeInt | None = None
    cache_write_tokens: NonNegativeInt | None = None
    cache_write_long_tokens: NonNegativeInt | None = None
    """Those of `cache_write_tokens` that are kept for longer, which costs more. OpenAI has no
    such field: the gateway adds it to answers from Anthropic."""
    audio_tokens: NonNegativeInt | None = None


class CompletionTokensDetails(WireModel):
    audio_tokens: NonNegativeInt | None = None


class CompletionUsage(WireModel):
    """Tokens used, as a provider reports them. Counts in the details are part of the totals."""

    prompt_tokens: NonNegativeInt
    completion_tokens: NonNegativeInt
    total_tokens: NonNegativeInt
    prompt_tokens_details: PromptTokensDetails | None = None
    completion_tokens_details: CompletionTokensDetails | None = None

    def token_counts(self) -> TokenCounts:
        """Split the tokens into what is charged at each rate.

        Cached, written and audio tokens are all included in `prompt_tokens`, and audio output
        in `completion_tokens`. If a provider reports more of them than the total, they are
        charged as reported: the money is already spent, and an error here would lose the
        record of it.
        """
        prompt = self.prompt_tokens_details or PromptTokensDetails()
        completion = self.completion_tokens_details or CompletionTokensDetails()
        cached = prompt.cached_tokens or 0
        written = prompt.cache_write_tokens or 0
        kept = min(written, prompt.cache_write_long_tokens or 0)
        audio_in = prompt.audio_tokens or 0
        audio_out = completion.audio_tokens or 0
        return TokenCounts(
            uncached_input=max(0, self.prompt_tokens - cached - written - audio_in),
            cached_input=cached,
            cache_write=written - kept,
            cache_write_long=kept,
            audio_input=audio_in,
            output=max(0, self.completion_tokens - audio_out),
            audio_output=audio_out,
        )


class ResponseMessage(WireModel):
    role: Literal["assistant"]
    content: str | None = None
    refusal: str | None = None
    tool_calls: list[ToolCall] | None = None


class Choice(WireModel):
    index: int
    message: ResponseMessage
    finish_reason: str | None


class ChatCompletion(WireModel):
    id: str
    object: Literal["chat.completion"]
    created: int
    model: str
    choices: list[Choice]
    usage: CompletionUsage | None = None
    service_tier: str | None = None


# Stream


class FunctionCallDelta(WireModel):
    name: str | None = None
    arguments: str | None = None
    """A fragment. The fragments with the same tool call index are joined in order."""


class ToolCallDelta(WireModel):
    """Part of a tool call. Only the first chunk of a call has its id, type and name."""

    index: int
    id: str | None = None
    type: str | None = None
    function: FunctionCallDelta | None = None


class Delta(WireModel):
    role: str | None = None
    content: str | None = None
    refusal: str | None = None
    tool_calls: list[ToolCallDelta] | None = None


class ChunkChoice(WireModel):
    index: int
    delta: Delta
    finish_reason: str | None = None


class ChatCompletionChunk(WireModel):
    id: str
    object: Literal["chat.completion.chunk"]
    created: int
    model: str
    choices: list[ChunkChoice]
    """Empty on the chunk that carries usage."""
    usage: CompletionUsage | None = None
    service_tier: str | None = None
