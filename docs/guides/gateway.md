# Run the gateway

The gateway takes requests in the OpenAI format and sends them to a provider. This guide runs it on your machine against the [fake provider](fake-provider.md), so it needs no account and costs nothing.

!!! warning "Not ready for real traffic"
    The gateway enforces limits and budgets, but it does not record usage yet. What a budget has spent is known only to Redis: if Redis loses its data, every budget starts again from zero.

```bash
just dev
```

This starts the fake provider and a gateway on port 8080 in front of it, and prints a gateway key for this run. The gateway serves the routes in `examples/config/local.yaml`, made into a snapshot as if it had kept one from a control plane, so it needs no database. Put the key in `KEY` and send the gateway a request:

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $KEY" \
  -d '{"model": "chat-default", "messages": [{"role": "user", "content": "Hello"}]}'
```

Stop both with Ctrl+C.

## Config from the control plane

Otherwise the gateway gets its config from the [control plane](admin-api.md), as signed snapshots ([ADR 0021](../adr/0021-config-snapshots.md)). It never connects to the database itself:

```bash
TALLYGATE_DATAPLANE_CONTROL_PLANE_URL=http://controlplane:8082 \
TALLYGATE_DATAPLANE_SNAPSHOT_FILE=/var/lib/tallygate/snapshot \
TALLYGATE_INTERNAL_SECRET=... TALLYGATE_KEK=... \
uv run tallygate dataplane
```

- It needs the control plane's internal secret, to check snapshots and to fetch them, and its key-encryption keys, to decrypt provider credentials.
- It asks for a new snapshot every 10 seconds, or `TALLYGATE_DATAPLANE_POLL_SECONDS`. One that is badly signed, or older than the one in use, is refused, and the one in use stays.
- With `TALLYGATE_DATAPLANE_REDIS_URL`, and `TALLYGATE_CONTROLPLANE_REDIS_URL` on the control plane, it also asks as soon as something changes. A revoked key then stops working within about two seconds. Without Redis, or while Redis is down, it stops working at the next poll: within 10 seconds by default. Redis carries no config, only the news that there is some, so it needs no secrets of its own.
- It keeps the last good snapshot in `TALLYGATE_DATAPLANE_SNAPSHOT_FILE`, and starts from it while the control plane is down. In Kubernetes, an `emptyDir` volume keeps the file across restarts of the container, which is enough to ride out a control plane outage; a new pod still needs the control plane once. A persistent volume keeps it for new pods too, at the cost of a volume per gateway. `/readyz` answers `200` once it has a snapshot from either place.
- A route's target that cannot be set up, for example because its provider type is not installed, is left out, and the log says why. A route with no target left answers `503 route_unavailable`. The other routes work.
- Policies and caches come with the snapshot, but are not applied yet. The log says so when they are loaded.
- Every request needs a gateway key from the admin API, as `Authorization: Bearer tg-live-...`, which is what the OpenAI SDKs send for their API key. To check keys, the gateway needs the control plane's pepper, in `TALLYGATE_PEPPER` or `TALLYGATE_DATAPLANE_PEPPER_FILE`.
- A key works only for its scopes (`chat`, `embeddings`, `models:read`), for its allowed routes if it has any, until it expires, and from the addresses in its allowlist if it has one. `/v1/models` lists only the routes the key may use.
- Behind a proxy, set `TALLYGATE_DATAPLANE_TRUSTED_PROXIES` to the proxies' networks, separated by commas. Only then is `X-Forwarded-For` read to find the client's address, as the [admin API](admin-api.md) does. A key without an allowlist does not need it.
- Versions only go up. If the store is restored from a backup, its versions can be lower than the ones gateways have kept: delete their snapshot files before they restart.

## What it serves

| Path | Notes |
| --- | --- |
| `POST /v1/chat/completions` | Fields the gateway does not know are passed on |
| `POST /v1/embeddings` | |
| `GET /v1/models` | The names of the routes, which are the model names to use in requests |
| `GET /healthz` | The process is alive |
| `GET /readyz` | The process has a configuration and can take requests |

Errors have OpenAI's shape, so the SDKs raise their usual exceptions. When a request is wrong, `param` says where, such as `messages[0].content`. An error never repeats what the request said.

A request over a [rate limit or a budget](#rate-limits-and-budgets) gets `429` or `402`.

Requests have limits of their own, because one that takes long to read holds up all the others:

| Limit | Value | Error |
| --- | --- | --- |
| Messages | 2,500 | 400 |
| Fields, objects and lists, all together. A tool call with its result has 16 | 15,000 | 400 |
| Items in lists, all together. This is mostly for embedding requests that are already split into tokens | 200,000 | 400 |
| Bytes | 32 MiB, or `TALLYGATE_DATAPLANE_MAX_REQUEST_BYTES` | 413 |

The second and third share one allowance: a request with half of the fields may have half of the items. [How these were chosen](../adr/0013-worker-model.md#limits-on-requests).

Parameters that the model does not take are [left out or refused](#parameters-that-a-model-does-not-take), never ignored without a word.

Every response has an `x-tallygate-request-id` header. The same id is in `x-request-id`, where the OpenAI SDKs look for it.

## Streaming

Add `"stream": true` to get the answer in pieces, as they are made.

- **Failures before the first content are ordinary errors**, with a status such as 429 or 504, once the route's [retries and fallbacks](#retries-and-fallbacks) are used up. The gateway waits for the first piece with any content before it sends a status, so a client may see nothing for as long as the provider thinks.
- **Failures after that end the stream with an error event**, `data: {"error": {...}}`, and no `[DONE]`. The OpenAI SDKs raise an exception for it.
- **A client that leaves cancels the request to the provider**, with or without streaming.

Usage is reported in the last chunk if the request has `"stream_options": {"include_usage": true}`. The gateway asks the provider for it in any case, because it has to know what an answer costs.

Each route can set four `timeouts`:

| Field | Limits the time |
| --- | --- |
| `connectMs` | to get a connection to the provider |
| `firstByteMs` | until the provider's answer begins |
| `idleMs` | between two pieces of the answer. Any bytes count, including comments that some providers send to keep the connection open |
| `totalMs` | for everything, every attempt and wait included, and the time that the client takes to read |

## Configuration

The gateway serves the credentials, providers, deployments and routes that the [admin API](admin-api.md) holds. Their specs are the `spec` of the [config documents](../reference/config-documents.md), and `examples/config/local.yaml` has a complete set for the fake provider. The process itself takes a few [settings](../reference/settings.md) from the environment.

To use a real provider, create a credential that holds its API key and a provider that uses it. As documents, the provider looks like this; through the admin API, the credential takes the secret itself instead of `valueFrom`:

```yaml
apiVersion: tallygate.dev/v1alpha1
kind: Credential
metadata:
  name: openai-key
spec:
  valueFrom: {env: OPENAI_API_KEY}
---
apiVersion: tallygate.dev/v1alpha1
kind: Provider
metadata:
  name: openai
spec:
  type: openai
  credential: openai-key
```

These are the provider types:

| Type | For |
| --- | --- |
| `openai` | OpenAI |
| `anthropic` | Anthropic. See [Claude models](#claude-models) |
| `vllm`, `ollama` | A vLLM or Ollama server. Ollama has a default address, `http://localhost:11434/v1` |
| `openai_compatible` | Any other server that speaks the OpenAI format. It needs a `baseUrl` |
| `fake` | The [fake provider](fake-provider.md) |

Servers that only almost speak the OpenAI format are common. For `openai_compatible`, `vllm` and `ollama`, the gateway fills in fields that are missing from an answer, such as `id`, `created` or `finish_reason`, turns the `developer` role into `system`, and accepts a stream without `[DONE]` at its end if there was a finish reason. Installed packages can [add types](../architecture.md) through the entry point group `tallygate.providers`.

### Claude models

A provider of the type `anthropic` answers the same OpenAI requests, so clients do not change. Everything here is written from Anthropic's documentation. It is **not yet verified against the live API**.

- **Tools.** Tool calls work with and without streaming, including several at once. Current models cannot be forced to call one, so a `tool_choice` of `required` or a function name is refused. For a model that can, such as Claude Haiku 5.5, set `forced_tool_choice: allow` in `paramSupport`.
- **Thinking.** Claude's reasoning is not shown as text. If an answer has some, the message also has a field `anthropic_content`, which comes with the last chunk when streaming. Send the message back as you got it and Claude can go on from its own reasoning. Without the field everything still works, but Claude has to think again.
- **Instructions.** `system` and `developer` messages at the beginning become Claude's system prompt. Later ones stay in the conversation, at the end of the user's turn. Models before Claude Opus 4.8, and Claude Sonnet 5, only take instructions at the beginning, so they get them there.
- **Structured output.** `response_format` works with `json_schema`. The older `json_object` is refused.
- **Effort.** `reasoning_effort` becomes Claude's effort. `none` and `minimal` become `low`, which is the lowest one.
- **Length.** Claude needs a limit for every answer. Without `max_completion_tokens` or `max_tokens` it is the deployment's `maxOutputTokens`.
- **Caching.** `cache_control` on a content part or a tool is passed on.
- **Not sent:** the `name` of a participant and the `detail` of an image, which Claude has no place for.

Requests use version `2026-10-21` of Anthropic's API. `settings.apiVersion` on the provider changes that.

### Parameters that a model does not take

Some models refuse parameters that most clients send, such as `temperature`. Each provider type has defaults for that, and a deployment can override them:

```yaml
kind: Deployment
spec:
  # ...
  paramSupport:
    temperature: drop
    logprobs: reject
    seed: allow
```

| Value | What happens |
| --- | --- |
| `drop` | The parameter is left out, and the `x-tallygate-dropped-params` response header names it |
| `reject` | The request goes to the route's other targets. If none takes it, the caller gets a 400 error that names the parameter |
| `allow` | The parameter is sent. If the provider refuses it, the caller gets that error |

Two names stand for ways to use a parameter: `forced_tool_choice`, for a `tool_choice` that makes the model call a tool, and `prefill`, for a last message from the assistant that the model should continue. [ADR 0009](../adr/0009-parameter-support.md) has the reasons.

## Retries and fallbacks

A route lists the deployments that can answer for it ([ADR 0023](../adr/0023-routing-and-retries.md)):

```yaml
kind: Route
metadata: {name: chat-default}
spec:
  strategy: priority
  targets:
    - {deployment: openai-gpt-4-1, priority: 1}
    - {deployment: anthropic-sonnet, priority: 2}
  retry:
    maxAttempts: 3
    retryOn: [rate_limited, overloaded, timeout, server_error]
    backoff: {initialMs: 200, maxMs: 2000, jitter: full}
  timeouts: {connectMs: 2000, firstByteMs: 30000, idleMs: 60000, totalMs: 300000}
```

- `priority` tries the lowest number first, and equal numbers in the order listed. `weighted` spreads requests by each target's `weight`, and falls back to the others in a random order by weight.
- A failed attempt is tried again when its kind is in `retryOn`, on the next target. After the last target it starts again at the first. `maxAttempts` counts every attempt, the first included. Other failures, such as a request the provider refuses, go straight to the caller.
- Moving to a deployment not tried yet does not wait. Trying one again waits `initialMs`, doubling each time up to `maxMs`, and at least as long as the provider's `Retry-After`. With `full` jitter the wait is a random part of that.
- `totalMs` is for the whole request, every attempt and wait included. A wait that would go past it ends the request with the last error.
- A request can make `totalMs` shorter for itself with an `x-tallygate-timeout-ms` header, in milliseconds. It cannot make it longer: a larger number gets the route's. A value that is not a whole number from 1 is refused with `400`.
- A stream is tried again only until it has sent something to read. After that, a failure ends the stream with an error event, because the caller has already seen part of the answer.
- When every attempt fails, the caller gets the last attempt's error.
- A target that cannot do what the request needs, such as embeddings, or that refuses one of its parameters, is skipped for it.

To see the order in which a route's deployments are tried, ask the control plane: `POST /admin/v1/routes/{name}/resolve`. It shows the stored config, not the breakers of any gateway process.

### Circuit breakers and the retry budget

Each gateway process keeps a circuit breaker for every deployment and a retry budget for every route. Neither is shared between processes. Both keep their state when the config changes.

- **A breaker opens** after 5 failed attempts in a row, or when at least half of at least 20 attempts in the last 10 seconds failed. A failure is a rate limit, overload, timeout, server error or a provider refusing the gateway's credential. A bad request, filtered content or a context that is too long says nothing about the deployment and does not count, and nor does a caller that leaves or a request that runs out of its own `totalMs`. A stream counts when it ends, so one that breaks after it started is a failure too.
- **An open breaker** keeps requests away for 30 seconds, then lets one through. If that one works the breaker closes, and if not it stays open for another 30 seconds. A stream works once it starts to answer. Skipping a deployment uses no attempt.
- **When every deployment of a route is open**, the caller gets `503 upstream_overloaded` at once, with `Retry-After` set to when the first one will be tried again, at least a second.
- **The retry budget** lets a route's retries and fallbacks be at most 20 percent of its requests over the last 10 seconds, plus 10 a second that are always allowed. Past that, the caller gets the failure without another attempt, so an outage cannot multiply the load on the providers that are left.

The numbers are [settings](../reference/settings.md): `TALLYGATE_DATAPLANE_BREAKER_FAILURES`, `..._BREAKER_FAILURE_RATE`, `..._BREAKER_MIN_ATTEMPTS`, `..._BREAKER_OPEN_SECONDS`, `..._RETRY_BUDGET_PERCENT` and `..._RETRY_BUDGET_PER_SECOND`.

## Rate limits and budgets

Both apply to a scope: a key, a project, a team, a route or the whole organisation. A request has to fit under every one it falls under ([ADR 0010](../adr/0010-budget-reservations.md)):

```yaml
kind: RateLimit
metadata: {name: search-burst}
spec:
  scope: {team: search}
  requestsPerMinute: 600
  inputTokensPerMinute: 2000000
  outputTokensPerMinute: 200000
  maxConcurrent: 50
---
kind: Budget
metadata: {name: search-monthly}
spec:
  scope: {team: search}
  period: month
  timezone: Europe/Oslo
  limitUsd: 2500
  action: block
```

Set `TALLYGATE_DATAPLANE_REDIS_URL`, so that all gateways count together. [Without Redis](#without-redis) each process counts by itself.

| Over | Status and code | What to do |
| --- | --- | --- |
| a rate limit | `429 rate_limit_exceeded`, with `Retry-After` | Wait. The OpenAI SDKs do so by themselves |
| a budget | `402 budget_exceeded`. The message names the budget and when it starts again | Lower `max_tokens`, or wait for the next period. The SDKs do not retry it |

A limit on a key also counts the keys that were rotated from it.

### Rate limits

- **They refill all the time**, not once a minute. With `requestsPerMinute: 60`, a caller that has been quiet can send 60 requests at once, and then one each second.
- **Tokens are estimated first and corrected later.** Before the call, the gateway counts a token for every two bytes of the request, or for every byte that is not ASCII, and the longest answer it allows. An image counts as 5,000. Once the answer is complete, it gives back what was not used.
- **`maxConcurrent`** counts a stream until it ends.
- **Answers say what is left**, and so does a `429`. If several limits apply, these are of the one with the least left:

| Header | For |
| --- | --- |
| `x-ratelimit-limit-requests`, `-input-tokens`, `-output-tokens` | The limit for a minute |
| `x-ratelimit-remaining-requests`, ... | What is left of it |
| `x-ratelimit-reset-requests`, ... | How long until all of it is back, such as `1.5s` |

### Budgets

- **The most a request could cost is reserved before it is sent**, and its real cost is counted when it ends. So requests that arrive together cannot spend more than the limit, but near the limit a request can be refused that would have fitted.
- **Callers should set `max_tokens`** or `max_completion_tokens`. Without one, the gateway reserves the deployment's `maxOutputTokens` and sends it to the provider as the limit. If that much output costs more than the whole budget, every such request is refused.
- **An answer that is not finished costs the most it could**, if the provider does not say what it used: when a caller leaves in the middle, a provider stops answering, or an attempt times out. A provider that answers with an error status costs nothing.
- **A retry after an attempt that may have cost something** is reserved as well. If the budget has no room for it, the caller gets the failure.
- **A deployment whose prices cannot tell what a request might cost**, such as one with a long prompt and no price for those, is skipped while a budget that blocks applies. If there is no other, the caller gets a `400`.
- **`action: alert`** counts but never refuses. Alerts are not sent yet.
- **A period** starts at midnight in the budget's `timezone`, for weeks on a Monday. A request counts in the period in which it started.
- **If a gateway dies**, what its requests had reserved comes back after the route's `totalMs` and another minute, or `TALLYGATE_DATAPLANE_LEASE_GRACE_SECONDS`.

### Without Redis

`onStoreFailure` on a rate limit or budget says what happens while Redis is down, slow or not configured ([ADR 0012](../adr/0012-without-redis.md)):

- `fail_open`, the default, counts in the gateway process. With several gateways, each allows the whole limit. A budget goes on from what the process last saw in Redis. What is spent during the outage is missing from the budget afterwards.
- `fail_closed` refuses the requests under that limit with `503 limits_unavailable`. Others are not affected.

Use one Redis server, with a replica if you like. Redis Cluster is not supported. Give it enough memory and `maxmemory-policy noeviction`: a counter that is evicted starts again.
