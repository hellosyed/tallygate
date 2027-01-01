# Changelog

Notable changes are listed here, in the style of [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Workspace with 17 typed packages and enforced import boundaries.
- Local infrastructure stack: Postgres, Redis, ClickHouse, OpenTelemetry collector, Jaeger, Prometheus and Grafana.
- Continuous integration for linting, types, tests, dependency audits and secret scanning.
- Documentation site with the target architecture and the first decision records.
- Money type and per-attempt cost calculation, exact to the micro-dollar.
- UUIDv7 ids that always increase, and a clock that tests can control.
- Error classes, typed exceptions and OpenAI-shaped error replies.
- Models for OpenAI chat completions, stream chunks, embeddings and model lists, which keep fields they do not know.
- Schemas for every kind of config document, with an example organisation in `examples/config/`.
- Generated reference and JSON Schema for config documents.
- Fake provider in the OpenAI and Anthropic formats, with scripted latency, failures and broken streams: `tallygate fake-provider`.
- Reader and writer for server-sent events.
- HTTP client for providers, which checks every address at the moment it connects and enforces four timeouts.
- Provider URLs are also checked against the same address rules when they are saved through the admin API.
- Benchmark of the time the gateway adds: `just load`.
- End-to-end tests with the official OpenAI SDK.
- Health endpoints, and an id on every response.
- Streaming that cancels the provider's work when the client leaves, notices a stalled provider, and reports a failure before the first content as an ordinary error.
- Data plane that serves chat completions, embeddings and the model list: `tallygate dataplane`.
- Limits on the number of messages and other parts in a request, checked before the request is read.
- Adapter interface for providers, which other packages can implement and register through an entry point.
- Provider types `vllm` and `ollama`. For these and for `openai_compatible`, answers with small mistakes in their format are repaired, and streams that end without `[DONE]` are accepted once they are finished.
- Token usage is always requested from providers when streaming. Callers see it only if they ask for it.
- `paramSupport` on deployments: parameters that a model does not take are dropped with a notice in the `x-tallygate-dropped-params` header, or rejected.
- Provider type `anthropic`: chat with Claude models in the OpenAI format, including images, structured output and instructions in the middle of a conversation.
- Tool calls with Claude models. The thinking that belongs to them is kept in an extra field of the message, `anthropic_content`, so that it goes back to Claude with the results.
- Streaming with Claude models, with token usage that includes cached and thinking tokens.
- The fake provider calls tools, thinks, and refuses in the Anthropic format what current Claude models refuse.
- Nightly check of the adapters against the real provider APIs: `just live`. It does nothing without keys.
- Benchmark of the time added to each chunk of a stream, and of a bare proxy to compare with.
- In streams from OpenAI and compatible servers, ordinary chunks after the first words are passed on without being validated. Chunks with usage, an error or the end of an answer are still read.
- Deployment prices for long prompts, service tiers, long-lived cache writes and audio. A cost that these prices cannot tell is reported as unpriced, never as too low.
- Postgres schema for every table of the first release, with migrations that ship in the `tallygate-store` package. The audit log is insert-only, enforced by the database.
- Repositories that read and write one organisation's rows. A check on the database engine refuses any statement without that organisation's filter, before it reaches Postgres.
- Envelope encryption for provider credentials: a data key per credential, wrapped by a key-encryption key from an environment variable or a file, with rotation that re-wraps data keys only.
- Admin API sign-in: password sessions with CSRF tokens, admin tokens for automation, and growing waits after wrong passwords, per email and address, that never lock an account.
- Roles in the admin API (organisation admin, and team admin, member, viewer and billing), and an audit log of every change, readable at `GET /admin/v1/audit-events`.
- Admin API endpoints for the organisation, users, teams and their members, and projects, with `ETag` and `If-Match` versions and cursor pagination.
- Gateway keys and admin tokens: shown once and stored only as HMACs, with scopes, route and address limits, revocation, and rotation that keeps the old key working for a grace period.
- Admin API endpoints for credentials, whose secrets are encrypted and never read back, and for providers and deployments with their prices.
- Admin API endpoints for routes, policies and their bindings, rate limits and budgets. Team admins manage those on their team, its projects and keys.
- `tallygate migrate`, `tallygate bootstrap`, which creates the first admin once, and `tallygate controlplane`. People can set their own password.
- Config snapshots: the control plane compiles the store into one signed snapshot, with a version that only goes up, and serves it to gateways on an internal port with `ETag` and `If-None-Match`.
- The gateway serves from those snapshots: it polls for them, refuses any that are badly signed or older, swaps them without disturbing requests in flight, and keeps the last good one on disk to start from while the control plane is down.
- The gateway checks gateway keys: their scopes, allowed routes, expiry and address allowlist. `/v1/models` lists only the routes a key may use.
- With Redis, the control plane tells gateways as soon as something they serve changes, so a revoked key stops working within about two seconds instead of at the next poll.
- `tallygate-sdk`, a typed asynchronous client for the admin API, generated from its OpenAPI description. CI fails when it is stale.
- File mode: with `TALLYGATE_CONTROLPLANE_CONFIG_DIR`, the control plane loads a directory of config documents into its store and keeps it in step with the files. The admin API then only reads what the files hold.
- Routes use all their targets: `priority` and `weighted` strategies, retries and fallbacks by kind of failure with backoff and jitter, and one total timeout for every attempt of a request. A stream is not retried once it has sent content. The fake provider counts requests by model.
- Circuit breakers per deployment, which skip a deployment that keeps failing and let one request through to try it again, and a retry budget per route that caps retries and fallbacks at a share of its traffic. Their numbers are `TALLYGATE_DATAPLANE_BREAKER_*` and `TALLYGATE_DATAPLANE_RETRY_BUDGET_*` settings.
- `POST /admin/v1/routes/{name}/resolve`, which shows the deployments a request for a route would try, in order, with their priorities and weights.
- An `x-tallygate-timeout-ms` request header that makes the route's total timeout shorter for that request.
- Fault-injection tests against real gateway and fake provider processes: fallback on 429, 5xx and timeouts, a breaker that opens and closes again when its provider is back, the retry budget, and no retry after a stream's first content.
- Rate limits for requests, input tokens, output tokens and requests in progress, shared by all gateways through Redis. Answers have `x-ratelimit-*` headers, and a request over a limit gets `429` with `Retry-After`.
- Budgets in US dollars for a day, week or month. The most a request could cost is reserved against every budget it falls under before it is sent, and the real cost is settled when it ends. A request that does not fit gets `402 budget_exceeded`.
- `onStoreFailure`: while Redis is unavailable, a limit counts in the gateway process (`fail_open`) or refuses with `503 limits_unavailable` (`fail_closed`).
- `GET /internal/v1/budget-state` on the control plane, with the settled totals of budgets, for gateways to start from if Redis loses its data. It is empty until usage is recorded.
- A `TALLYGATE_DATAPLANE_LEASE_GRACE_SECONDS` setting: how long after a request's timeout its reservation comes back if its gateway died.
