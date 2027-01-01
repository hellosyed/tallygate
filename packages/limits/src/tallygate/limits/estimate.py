"""The most tokens a request can use, and the most it can cost (ADR 0010).

These numbers are high on purpose. What is reserved has to cover what is spent, and the rest
is given back as soon as the answer is complete.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import product
from typing import TYPE_CHECKING

from tallygate.core.money import (
    DEFAULT_SERVICE_TIERS,
    Money,
    Pricing,
    TokenCounts,
    Unpriced,
    attempt_cost,
)
from tallygate.core.openai.chat import ImagePart, OtherPart

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tallygate.core.openai.chat import ChatCompletionRequest, ContentPart

IMAGE_TOKENS = 5_000
"""For one image. The largest that Claude models make of one is 4,784 (checked 2027-01-01)."""
TOOLS_TOKENS = 1_000
"""For the instructions that a provider adds to the prompt when there are tools."""
_ASCII = bytes(range(128))


@dataclass(frozen=True, slots=True, kw_only=True)
class Uses:
    """What a request may use that has a price of its own."""

    audio_input: bool = False
    audio_output: bool = False
    long_cache: bool = False
    service_tier: str | None = None
    """The one the caller asks for."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Estimate:
    """An upper bound on the tokens of a request, before it is known who will answer it."""

    input: int
    is_whole: bool = True
    """Whether `input` counts everything. It cannot count a file that is only named."""
    output: int | None = 0
    """For each answer. `None` if the caller sets no limit."""
    answers: int = 1
    uses: Uses = Uses()

    def input_for(self, context_window: int | None) -> int | None:
        """`None` if nothing says how large the input can be. A provider refuses a request that
        does not fit in the context window, so the input is never more than that."""
        if context_window is None:
            return self.input if self.is_whole else None
        return min(self.input, context_window) if self.is_whole else context_window

    def output_for(self, max_output_tokens: int | None) -> int:
        """Over all answers. For callers without a limit it is the deployment's, which has to
        be sent with the request."""
        limit = max_output_tokens or 0 if self.output is None else self.output
        return limit * self.answers


def estimate_text(body: bytes) -> int:
    """A token for every two bytes of ASCII, and for every byte of anything else.

    `body` is a request in JSON. Its quotes and names more than make up for the few tokens that
    providers add to each message.
    """
    other = 0 if body.isascii() else len(body.translate(None, _ASCII))
    return (len(body) - other + 1) // 2 + other


def estimate_embedding(body: bytes) -> Estimate:
    return Estimate(input=estimate_text(body))


def output_limit(request: ChatCompletionRequest) -> int | None:
    """The most tokens that the request lets each answer have."""
    limits = [limit for limit in (request.max_completion_tokens, request.max_tokens) if limit]
    # Servers differ in which of the two they follow.
    return max(limits, default=None)


def estimate_chat(request: ChatCompletionRequest, body: bytes) -> Estimate:
    """`body` is what `request` was read from. Takes time in proportion to its size."""
    tokens = estimate_text(body)
    is_whole = True
    audio = False
    for part in _parts(request):
        if isinstance(part, ImagePart):
            # The image itself is not text: base64 would count for hundreds of times too much.
            inline = len(part.image_url.url) if part.image_url.url.startswith("data:") else 0
            tokens += IMAGE_TOKENS - inline // 2
        elif isinstance(part, OtherPart):
            audio = audio or part.type == "input_audio"
            is_whole = is_whole and _is_inline(part)
    if request.tools:
        tokens += TOOLS_TOKENS
    extra = request.__pydantic_extra__
    modalities, tier = extra.get("modalities"), extra.get("service_tier")
    speaks = isinstance(modalities, list) and "audio" in modalities
    return Estimate(
        input=tokens,
        is_whole=is_whole,
        output=output_limit(request),
        answers=request.n or 1,
        uses=Uses(
            # What the model said earlier in the conversation is sent back as audio, too.
            audio_input=audio or speaks,
            audio_output=speaks,
            long_cache=(b'"cache_control"' in body and b'"1h"' in body)
            or extra.get("prompt_cache_retention") not in {None, "in_memory"},
            service_tier=tier if isinstance(tier, str) else None,
        ),
    )


def highest_cost(
    pricing: Pricing, uses: Uses, *, input_tokens: int, output: int
) -> Money | Unpriced:
    """The most that one attempt can cost: every token at the dearest price it could get.

    `Unpriced` if the prices leave out something that the request may use.
    """
    highest = Money(0)
    for tier in _tiers(pricing, uses.service_tier):
        prices = pricing if tier is None else pricing.service_tiers.get(tier, pricing)
        sizes = {input_tokens}
        if prices.long_context is not None:
            # The real input may be on the other side of the threshold, where another kind of
            # token may be the dearest.
            sizes.add(min(input_tokens, prices.long_context.above_input_tokens))
        for size, (taken, given) in product(sizes, _kinds(uses)):
            tokens = TokenCounts(**{taken: size, given: output})
            cost = attempt_cost(pricing, tokens, service_tier=tier)
            if isinstance(cost, Unpriced):
                return cost
            highest = max(highest, cost)
    return highest


def _tiers(pricing: Pricing, asked: str | None) -> list[str | None]:
    if asked is None or asked == "auto":
        # The provider's own settings decide, and the gateway does not see those.
        return [None, *pricing.service_tiers]
    return [None] if asked in DEFAULT_SERVICE_TIERS else [None, asked]


def _kinds(uses: Uses) -> Iterator[tuple[str, str]]:
    taken = ["uncached_input", "cached_input", "cache_write"]
    if uses.long_cache:
        taken.append("cache_write_long")
    if uses.audio_input:
        taken.append("audio_input")
    given = ["output", "audio_output"] if uses.audio_output else ["output"]
    return product(taken, given)


def _parts(request: ChatCompletionRequest) -> Iterator[ContentPart]:
    for message in request.messages:
        if isinstance(message.content, list):
            yield from message.content


def _is_inline(part: OtherPart) -> bool:
    """Whether all of it is in the request, and not only a name or an address."""
    if part.type == "input_audio":
        return True
    file = part.__pydantic_extra__.get("file")
    return part.type == "file" and isinstance(file, dict) and bool(file.get("file_data"))
