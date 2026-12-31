# 0012. Limits when Redis is unavailable

- Status: accepted
- Date: 2027-01-01

## Context

Rate limits, concurrency limits and budgets are counted in Redis, which every gateway shares. The gateway has to do something with a request that arrives while Redis is down or slow.

Refusing everything turns an outage of a counter into an outage of every application. Letting everything through removes the limits at the moment when nobody is watching them. Which of the two is worse depends on the limit: a provider's rate limit forgives, a customer's hard budget may not.

## Decision

### Each limit chooses

- `onStoreFailure` on a rate limit or budget says what happens to the requests that fall under it. A request that falls under several is refused if any of them says `fail_closed`.
- `fail_open`, the default, applies the limit with counters in the gateway process.
- `fail_closed` refuses with `503`, the code `limits_unavailable` and a `Retry-After`. It is not a `429` or `402`, because the request is not over any limit that the gateway knows of.
- A budget with `action: alert` never refuses, whatever its `onStoreFailure`.
- Requests under no limit at all are not affected.

### Local counters

- They follow the same rules as those in Redis, with the full limit. The gateway does not know how many others there are, so with N gateways up to N times the limit can pass during an outage.
- A budget starts from the highest of three numbers: the settled total from the control plane, what this process last saw in Redis as spent, and what it has counted locally since.
- They are kept when Redis comes back, so that a connection that comes and goes does not start every limit again each time.
- What was spent locally is not added to Redis afterwards. The usage pipeline settles it from usage events, which do not pass through these counters.

### Noticing

- A call to Redis may take 250 ms. After that, or after any error, the gateway uses local counters for a second without asking Redis, and then lets one request try again. An outage costs one request in each second 250 ms, and the others nothing.
- A gateway that has no Redis configured behaves as if Redis were always down, and says so in its log when the config has limits.
- When a call fails, the reservation may still have been made. The gateway settles it in Redis too when the request ends, which does nothing if there was none ([ADR 0010](0010-budget-reservations.md)).

### Settling

- A request ends without waiting for its settlement, which runs in the background. It is tried again for a few seconds, and then given up with a line in the log: the reservation comes back with its lease.
- On shutdown the gateway waits up to five seconds for what is still being settled.

## Consequences

- With `fail_open`, a budget can be overspent during an outage by what each gateway lets through on its own.
- With `fail_closed`, applications stop while Redis is down, even if the budget has plenty of room.
- A gateway that starts during an outage knows only the settled totals.
- Until the usage pipeline is there, what was spent during an outage is missing from the budget once Redis is back.
