# 0023. Routing, retries and circuit breakers

- Status: accepted
- Date: 2026-12-25

## Context

A route lists the deployments that can answer for one model alias, with a strategy, a retry policy and four timeouts ([config documents](../reference/config-documents.md)). Until now the gateway served each route from its first enabled target and made one attempt.

Providers fail in ways a client cannot fix by itself: rate limits, overload, slow answers, outages. The gateway should spread traffic as the route says, move to the next target when an attempt fails for a reason worth retrying, and stop sending to a deployment that keeps failing. It must do this without multiplying the load during an outage, and without retrying anything the caller has already started to read.

[ADR 0003](0003-upstream-http-client.md) already gives each attempt its connect, first-byte, idle and total timeouts. The total in a route is documented as covering the whole request, retries included.

## Decision

### Order of targets

- One pure function in `tallygate.config` turns a route into the order its targets are tried in. Both planes use it: the gateway for traffic, the control plane to show the order.
- `priority` sorts by priority, and equal priorities stay in the order they are listed.
- `weighted` draws every target at random, by weight, without putting any back. The first draw takes the traffic and the rest are the fallback order, so a route of two equal targets falls back to the other one.
- The random source is passed in, so tests choose the draw.
- A target whose deployment is disabled is left out. One that cannot be set up is left out too, and the log says why. The route is unavailable only when no target is left.
- A target without what the request needs, such as embeddings, is skipped for that request. So is one that refuses a parameter of the request. If every target refuses, the caller gets the refusal.

### Attempts

- `maxAttempts` counts every attempt of one request over all targets, the first included.
- Attempts go through the targets in order and start again at the first after the last. A route with one target retries that target.
- Another attempt follows only an upstream failure whose class is in `retryOn`. Any other error ends the request.
- If a target refuses the request after an earlier attempt failed, the caller gets that earlier failure. The caller chose the route, not this target, and can retry the failure but cannot fix the refusal.
- When no attempt is left, the caller gets the last attempt's error.
- Parameter support ([ADR 0009](0009-parameter-support.md)) is applied to the caller's request for each target. The header that names dropped parameters describes the target that answered.

### Waiting between attempts

- Moving to a deployment that has not been tried in this request does not wait. The point of a fallback is that the other deployment is healthy.
- Trying a deployment again waits `initialMs`, doubling each time, up to `maxMs`. With `full` jitter the wait is a random part of that, so that many gateways do not retry in step.
- A `Retry-After` from the provider raises the wait for that deployment.
- A wait that would pass the request's deadline ends the request instead.

### One deadline

- The request's deadline is fixed when its first attempt starts: `totalMs` from then.
- Each attempt is given what is left as its total, and keeps its own connect, first-byte and idle timeouts within that.
- No attempt starts in the last 10 ms before the deadline, nor after a wait that ended that late: it could reach the provider, which may bill it, and be cut off at once. The caller gets the last attempt's error, or a timeout if none was made. Such an attempt takes no breaker probe and no retry budget.
- A request can ask for a shorter total than its route's, never a longer one, with the `x-tallygate-timeout-ms` header. A longer one is the route's, since callers do not see that, and anything but a whole number of milliseconds from 1 is a `400`. A timeout at a deadline the caller chose says nothing about the deployment, so it is not a breaker failure.

### Streams

- An attempt is committed once it has a part with content for the caller, or 100 parts without one. That rule is in one place, which the executor and the streaming response both use.
- Before that point, a failure of any kind (an error status, a stall, a dropped connection, an error event) is a failed attempt like any other, and the caller has seen nothing.
- After that point there are no more attempts. A failure ends the stream with an error event, as before: a half-sent answer cannot be retried without the caller noticing.
- The whole executor, waits included, runs while the gateway watches for the client to leave, and stops if it does.

### Retry budget

- Each route has a retry budget in each gateway process. Retries may be at most 20 percent of the route's requests over the last 10 seconds, plus 10 retries a second that are always allowed, so that a route with little traffic can still fall back.
- A fallback to another target counts as a retry: it is an extra call to a provider.
- When the budget is used up, the request ends with its last error.
- The numbers are gateway settings, not route fields.

### Circuit breakers

- Each deployment has a breaker in each gateway process.
- It opens after 5 failed attempts in a row, or when at least half of at least 20 attempts in the last 10 seconds have failed. It stays open for 30 seconds, then lets one attempt through as a probe. A probe that succeeds closes it, and one that fails opens it again.
- A failure is a `rate_limited`, `overloaded`, `timeout`, `server_error` or `auth_error` attempt. A bad request, filtered content or too long a context says something about the request, not the deployment, so they do not count. Neither does a client that leaves, or an attempt cut short by the request's own deadline.
- A streamed attempt counts once, when it ends: a success if it finishes, a failure if it breaks, even after it has started, and neither if the caller stops reading. A probe that streams closes the breaker as soon as it starts to answer, so that others need not wait for its end; how it ends still counts. An attempt that started before the breaker opened or closed is not counted after it, and is never taken for the probe.
- A target whose breaker is open is skipped. That costs no attempt and no retry budget. When every target is open, the request fails at once with `503` and a `Retry-After` until the earliest probe, at least a second. After an attempt has failed, it ends with that failure instead.
- Breakers and budgets live outside the config the gateway serves from, so they survive a new snapshot. Those of deployments and routes that were removed are dropped.
- The numbers are gateway settings, not deployment fields.

## Consequences

- A route whose first target is rate limited answers from the next one, and the caller does not see the first failure.
- With several gateway processes, each counts its own budget and breakers. A deployment can be open in one and closed in another, and the control plane's resolve endpoint shows only the configured order.
- A retry that a provider may bill is not yet covered by a budget reservation. That comes with budgets.
- Per-route and per-deployment breaker and budget numbers could become document fields later, if one set of numbers does not fit every provider.
