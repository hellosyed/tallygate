# 0015: Prices that depend on the request

Status: accepted, 2026-12-22. Covers what [ADR 0006](0006-money-and-rounding.md) left out.

## Context

ADR 0006 gives each deployment one set of prices. Providers charge more in several cases that one set cannot describe:

- **Long prompts.** Above a number of input tokens, some models charge more for the whole request, not only for the tokens past the threshold. On OpenAI's price list on 2026-12-22, several models charge twice the input price and one and a half times the output price above 272,000 input tokens, cached input included. Anthropic's Claude Haiku 5.5 charges five times every rate above 100,000 input tokens, cache reads and writes included.
- **Cache writes that last longer.** Anthropic charges 1.25 times the input price for a cache entry that lasts five minutes and twice the input price for one that lasts an hour. OpenAI lists two lifetimes as well.
- **Audio.** OpenAI's audio tokens cost several times its text tokens and are reported inside the ordinary totals.
- **Service tiers.** OpenAI's `flex` costs half, and `priority` or fast processing twice, the ordinary price. The answer says which tier was used.

A cost recorded too low is worse than none. Budgets will refuse requests on the strength of these numbers, so a low cost would let a team spend past its limit.

## Decision

- **A threshold is part of a deployment's prices.** `longContext` names a number of input tokens and the complete set of prices above it. A request whose input is **more than** the number is priced entirely at the higher prices. Every kind of input token counts: uncached, cached, cache writes and audio. The prices above the threshold are a full set, not a multiplier, because providers do not raise every rate by the same factor.
- **A service tier replaces all prices.** `serviceTiers` maps the name a provider reports, such as `flex`, to a full set of prices, which can have a threshold of its own. No reported tier, or `default`, means the ordinary prices. Tiers do not nest.
- **Long-lived cache writes and audio are their own kinds of token**, with their own prices. Unlike cached input and short cache writes, they do not fall back to the input price, because that would usually be far too low.
- **What the prices cannot tell is refused.** `attempt_cost` returns either an amount or `Unpriced` with a reason, never an amount that might be too low. This happens for a request above a threshold whose prices are not given, for a service tier that is not listed, and for long-lived cache writes or audio without a price. It is a return value and not an exception, because at the time of settling the provider has already been paid, and the caller has to record that something was spent.
- An operator who knows that a model charges more for long prompts, but not how much, can still declare the threshold without prices. Requests above it then cannot be priced, which is safer than pricing them at the ordinary rate.

## Consequences

- One function still computes every cost, and the rounding of ADR 0006 is unchanged: a request is priced with one set of prices and rounded up once.
- Refusing before the provider is called needs an estimate of the input, which the data plane does not make yet. Until it does, such requests are sent, and `Unpriced` is what the code that records costs gets back.
- A budget reservation has to assume the highest prices a request could reach: the prices above the threshold, and the dearest service tier the caller may ask for.
- Adapters report one kind of cache write so far. Until the Anthropic adapter reports one-hour writes apart, they are counted as short writes and priced too low.
- Providers' other multipliers, such as a surcharge for processing in one region, are not modelled. If a deployment always uses one, its prices can include it.
