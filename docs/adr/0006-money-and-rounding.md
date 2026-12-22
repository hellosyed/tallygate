# 0006: Money is integer micro-dollars, rounded up once per attempt

Status: accepted, 2026-12-21

## Context

One request costs a fraction of a cent, and a budget is the sum of millions of them. Binary floats cannot hold most decimal prices exactly, so their errors add up and two services adding the same numbers in a different order can disagree.

Whole micro-dollars (1 USD = 1,000,000) are fine enough for the cost of a request but not for the price of a token. At $0.15 per million tokens, one token costs 0.15 micro-dollars. Rounding each token, or each kind of token, would overcharge badly on small requests.

Providers also charge different rates for different input tokens. OpenAI and Anthropic both price a token as ordinary input, as a cache read or as a cache write, and a token is only ever one of these.

## Decision

- **Amounts are integer micro-dollars** in a `Money` type. It cannot be built from a float, and it has no multiplication or division, so a cost can only come from the one function that knows how to round.
- **Prices are integer micro-dollars per million tokens.** The usual published prices are exact in this unit.
- **A cost is rounded once.** Tokens times price is summed over all kinds of token as integers, divided by a million at the end, and rounded **up**. The fixed fee per request is already a whole number and is added afterwards.
- **The unit of rounding is one provider attempt**, because that is what a provider bills. A request with two billed attempts is the sum of two rounded costs.
- **The four kinds of token do not overlap**: uncached input, cached input, cache writes and output. A deployment without a cache price charges its ordinary input price for those tokens.
- `attempt_cost` in `tallygate.core` is the only implementation. The data plane, the ledger, reports and tests all call it.

Config documents give prices in dollars, because people read price lists in dollars. They are converted exactly, and an amount finer than a micro-dollar is an error, not a rounding.

## Consequences

- A recorded cost is never below the exact cost, and is above it by less than one micro-dollar per attempt. At a million attempts that is at most one dollar.
- Costs add up the same in any order.
- Totals computed from summed token counts can come out slightly lower than the sum of recorded costs. Reports must add up recorded costs, not recompute them.
- **Not covered here: prices that depend on the request.** [ADR 0015](0015-prices-that-depend-on-the-request.md) covers them. Some models charge a higher rate for the whole request above a context length (272,000 input tokens on several OpenAI models), for a longer cache lifetime, for audio, or for another service tier. One deployment has one set of prices, so the recorded cost of such a request is too low.
