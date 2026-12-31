# 0010. Budgets reserve before they spend

- Status: accepted
- Date: 2027-01-01

## Context

What a request costs is known only when its answer is complete. If the gateway checked a budget, called the provider and then added the cost, any number of requests could pass the check before the first one was counted. A budget of $1 could then be overspent by as much as the traffic allows.

Budgets also stack: one request can fall under the budgets of its key, project, team, route and organisation at once. And the process that serves a request can die at any point between the check and the count.

The promise to keep is this: **the settled cost of a period does not pass the limit of a budget that blocks**, however many requests arrive at once and however many gateways there are.

## Decision

### Reserve, call, settle

- Before a provider is called, the gateway **reserves** the most that the request could cost against every budget it falls under. When the answer is complete, it **settles**: the reservation goes, and the real cost is added to what was spent.
- A request is admitted when `spent + reserved + its own amount` is within the limit of every budget that blocks. A budget with `action: alert` is counted in the same way but never refuses.
- One Lua script in Redis checks every rate limit, concurrency limit and budget of a request, and then takes from all of them, or from none. That is one round trip, and nothing can come between the check and the change.
- A request over a budget gets `402` with the code `budget_exceeded`. A `429` would be wrong: the OpenAI SDKs retry it by themselves, and a budget does not free up in seconds.
- A request that falls under no limit and no budget does not touch Redis.

### The amount is an upper bound

- **Input** is estimated from the size of the request body: one token for every two bytes of ASCII, and one for every byte of anything else. English text has about four characters to a token, so this is usually about twice the real number. An image counts as 5,000 tokens. The estimate never passes the deployment's `contextWindow`.
- **Output** is the caller's limit times the number of answers it asks for. A caller that sets no limit gets the deployment's `maxOutputTokens`, and the gateway **sends that limit to the provider**, because a bound that the provider does not know about is not a bound. It does this only for requests that fall under a budget or an output limit. Others are passed on as they came.
- **Prices** are the dearest the request could get: every input token at the dearest kind of input, the prices above a long-prompt threshold if the estimate passes it, and the dearest service tier the deployment lists.
- The amount is the highest over all targets that the request could go to, since a fallback can land on any of them.
- If the prices of a deployment cannot tell what a request might cost ([ADR 0015](0015-prices-that-depend-on-the-request.md)), it is not sent there while a blocking budget applies. If that leaves no target, the caller gets a `400` that says why.

### Retries

- A failed attempt may still be billed. Before a retry that follows one, the gateway adds the full amount to the reservation once more, in the same atomic way. If a budget has no room for it, there is no retry, and the caller gets the error of the last attempt.
- An attempt counts as **not billed** if the provider was never reached, or if it answered with an error status. Providers charge for answers, and those have none. An attempt that timed out, lost its connection or failed inside a `200` response **may be billed**.

### What is settled

- An attempt with a usage report costs what `attempt_cost` says.
- An attempt that may be billed but has no usage report is settled at its upper bound. This happens when a caller leaves in the middle of a stream, or a provider stops answering. The gateway cannot do better: it sees the text that was sent, but not reasoning tokens, which are billed as well. ADR 0015 already decided that a cost recorded too low is worse than one that is too high.
- If the real cost is above the reservation, the real cost is recorded. The budget shows the true figure, even if it is over the limit, and refuses the next request.

### A reservation is a lease

A budget has three keys in Redis for each period:

| Key | Type | Holds |
|---|---|---|
| `tallygate:bud:{budget}:{period start}` | hash | `spent` and `reserved`, in micro-dollars |
| `tallygate:bud:{budget}:{period start}:amounts` | hash | request id to reserved amount |
| `tallygate:bud:{budget}:{period start}:leases` | sorted set | request id by the time its lease ends |

- A lease is as long as the request's total timeout plus 60 seconds. No request can run for longer, so a lease that has ended belongs to a process that died or lost Redis.
- Every reservation first sweeps the leases that have ended: their amounts leave `reserved`. No other process has to notice the crash.
- A swept reservation leaves a marker for a day. Settling it late still adds the cost, because the money was spent. Then the marker goes too.
- Settling looks up the reservation by request id and removes it in the same step. A second settle finds nothing and does nothing, so the gateway can safely repeat one that timed out.
- Releasing is settling at zero.

### Periods

- A day, week or month starts at midnight in the budget's time zone. Weeks start on Monday.
- A request belongs to the period in which it was reserved, even if it ends in the next one.
- The keys of a period expire two days after it ends.

### If Redis loses its data

- The control plane serves the settled totals of each budget at `/internal/v1/budget-state`. Gateways poll them together with the snapshot. They are not part of it, because a snapshot's version should change only when the config does.
- A gateway sends the total it knows with every reservation. The script uses it only if the budget has no `spent` yet.

## Failures, worked through

| What happens | What the budget shows |
|---|---|
| 200 requests arrive at once with $1.00 left | Reservations are made one after another. Once $1.00 is reserved, the rest get `402`, although some of them might have fitted after the first ones settle at less |
| The gateway dies before it calls the provider | The amount stays reserved until the lease ends, then it returns |
| The gateway dies during the call | The same, and what the provider charged is never settled. The usage pipeline cannot know about it either |
| The caller leaves in the middle of an answer | The provider is cancelled and the attempt is settled at its upper bound |
| An attempt times out and the next one succeeds | Both amounts were reserved. The first is settled at its upper bound and the second at its cost |
| An attempt gets a `429` or `500` and the next one succeeds | Only the second one costs anything |
| The reply to a reservation is lost | The gateway does not know if it was made. It settles it all the same when the request ends, which does nothing if there was none |
| The reply to a settle is lost | The gateway repeats it. The second one does nothing |
| Redis is down when a request ends | The gateway tries again for a few seconds. After that the reservation comes back with its lease, and this cost is missing from the live counter |
| A process stalls past its lease and then settles | The cost is added. If others were admitted into the room it left, the total can pass the limit by this cost. The lease is a minute longer than any request, so this takes a process that was suspended |
| A request runs over the end of a period | It is settled in the period it started in |
| Redis loses everything | Counters start from the settled totals. Reservations and costs that are not settled yet are invisible |
| The limit is lowered below what was spent | Everything is refused until the next period |

## Consequences

- Near its limit, a budget refuses requests that might have fitted, because it counts what they could cost. Callers that set `max_tokens` get closer to the limit than those that do not.
- A small budget and a large `maxOutputTokens` do not go together. If one answer could cost more than the whole budget, every request without a `max_tokens` is refused.
- Applications whose users often stop answers half way pay for it in their budget, although the provider may charge less. Lower output limits make this smaller.
- The estimate of the input is high but not a proof. Text made of rare symbols can have more tokens than half its bytes, and some models count more than 5,000 tokens for an image. A caller can pass a budget by that difference, which then shows in what was spent.
- Until the usage pipeline fills the ledger, the settled totals are empty, and a Redis that loses its data starts every budget again from zero.
- All keys of a request have to be on one Redis server. Redis Cluster is not supported. The architecture has one primary with a replica.
