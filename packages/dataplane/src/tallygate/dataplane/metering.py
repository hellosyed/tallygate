"""What the attempts of one request may use, and what they used (ADR 0010)."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from tallygate.core.errors import GatewayError, UpstreamError
from tallygate.core.money import Money, Unpriced, attempt_cost
from tallygate.limits.estimate import highest_cost, output_limit
from tallygate.providers.param_support import Handling

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from tallygate.core.money import Pricing
    from tallygate.core.openai.chat import ChatCompletionRequest
    from tallygate.dataplane.runtime import Target
    from tallygate.limits.estimate import Estimate
    from tallygate.limits.limiter import Grant
    from tallygate.providers.adapter import Answer, StreamPart

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True, kw_only=True)
class Bound:
    """The most that one attempt at a target can use."""

    pricing: Pricing
    input_tokens: int
    output_tokens: int
    cost: Money | Unpriced

    @classmethod
    def of(cls, target: Target, estimate: Estimate) -> Bound:
        tokens = estimate.input_for(target.context_window)
        output = estimate.output_for(target.deployment.max_output_tokens)
        return cls(
            pricing=target.pricing,
            # Without a bound, what can be counted is the best there is for a rate limit.
            input_tokens=estimate.input if tokens is None else tokens,
            output_tokens=output,
            cost=(
                Unpriced("it is not known how long a file in the request is")
                if tokens is None
                else highest_cost(target.pricing, estimate.uses, input_tokens=tokens, output=output)
            ),
        )


def with_output_limit(request: ChatCompletionRequest, target: Target) -> ChatCompletionRequest:
    """The request with the deployment's limit, if it has none of its own.

    A limit that the provider does not know about would be no limit. If the deployment takes no
    such parameter, its `maxOutputTokens` has to be what the model itself stops at.
    """
    if output_limit(request) is not None:
        return request
    for name in target.adapter.output_limit_params:
        if target.param_support.of(name) is Handling.ALLOW:
            return request.model_copy(update={name: target.deployment.max_output_tokens})
    return request


class Attempted:
    """Gets what the provider reports about one attempt."""

    def __init__(self) -> None:
        self.reported: Answer | StreamPart | None = None
        """The last one with a usage report."""

    def saw(self, answer: Answer | StreamPart) -> None:
        if answer.usage is not None:
            self.reported = answer

    async def watching(self, parts: AsyncIterator[StreamPart]) -> AsyncIterator[StreamPart]:
        async for part in parts:
            self.saw(part)
            yield part


class Bill:
    """Adds up what the attempts of a request used, and settles it at the end."""

    def __init__(self, grant: Grant) -> None:
        self._grant = grant
        self.headers = grant.headers
        self._spent = Money(0)
        self._input_tokens = 0
        self._output_tokens = 0
        self._is_reserved = True
        """Whether the reservation has room for another attempt."""

    async def affords_another(self) -> bool:
        """Before a retry: reserve its cost as well, unless the last attempt cost nothing."""
        if not self._is_reserved:
            self._is_reserved = await self._grant.top_up()
        return self._is_reserved

    @contextmanager
    def attempt(self, bound: Bound) -> Iterator[Attempted]:
        """Count what happens in the block. Unless it is known to cost nothing, it costs what
        the provider reports, or the most it can if there is no report."""
        attempted = Attempted()
        may_be_billed = True
        try:
            yield attempted
        except GatewayError as error:
            # Only a provider's error can come after the provider was asked.
            may_be_billed = isinstance(error, UpstreamError) and error.may_be_billed
            raise
        finally:
            if may_be_billed:
                self._is_reserved = False
                self._add(bound, attempted.reported)

    def _add(self, bound: Bound, reported: Answer | StreamPart | None) -> None:
        most = Money(0) if isinstance(bound.cost, Unpriced) else bound.cost
        if reported is None or reported.usage is None:
            self._spent += most
            self._input_tokens += bound.input_tokens
            self._output_tokens += bound.output_tokens
            return
        tokens = reported.usage.token_counts()
        cost = attempt_cost(bound.pricing, tokens, service_tier=reported.service_tier)
        if isinstance(cost, Unpriced):
            logger.warning("counting the most that an answer could cost: %s", cost.reason)
            cost = most
        self._spent += cost
        self._input_tokens += tokens.input
        self._output_tokens += tokens.output + tokens.audio_output

    async def end(self) -> None:
        await self._grant.end(
            spent=self._spent,
            input_tokens=self._input_tokens,
            output_tokens=self._output_tokens,
        )
