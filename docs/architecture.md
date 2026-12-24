# Architecture

This page describes the target design for `v0.1.0`. Most of it is not built yet; the [changelog](https://github.com/hellosyed/tallygate/blob/main/CHANGELOG.md) lists what is.

## What it is for

Several teams in one company call several model providers. Someone has to own the provider keys, stop one team from spending another's budget, keep applications running when a provider fails, and explain the bill. TallyGate does that job, and is designed around three positions:

- **Operated like infrastructure.** Configuration is a versioned snapshot that the gateway caches. It keeps serving if the control plane or its database goes away. Anything the console can change is also a YAML document that can be reviewed and applied from git.
- **No relational database on the request path.** Authentication, routing and policy come from memory. Limits and budgets take one Redis round trip. Usage leaves as events.
- **Every control is open.** Team budgets, roles, the audit log and per-team guardrails are part of the open source build.

### Goals

- Drop-in for the OpenAI SDKs: change `base_url` and the API key, nothing else.
- Overhead that is small next to model latency.
- Spend limits that hold under concurrency, with costs accurate to the micro-dollar.
- Provider failures handled by retries, fallbacks and circuit breakers, with each decision visible in traces.
- Runs on a laptop with Docker Compose and on Kubernetes with one Helm chart.

### Not goals

- Hosting models. TallyGate calls vLLM or Ollama; it does not replace them.
- Managing prompts or running agents.
- Matching the raw throughput of a C++ or Rust proxy. Python is a deliberate trade for extensibility, and the data plane scales out.
- Billing external customers. Tenancy is for teams inside one company.

## Components

```mermaid
flowchart LR
    apps["Applications<br/>OpenAI SDKs, curl"] --> dp["Data plane<br/>stateless"]
    dp --> providers["Model providers<br/>OpenAI, Anthropic,<br/>OpenAI-compatible"]
    dp <-->|"limits, budgets,<br/>cache"| redis[("Redis")]
    dp -.->|"usage events"| redis
    redis -.-> ing["Ingestor"]
    ing --> ch[("ClickHouse<br/>one row per request")]
    ing -->|"budget ledger"| pg[("Postgres<br/>config, audit log")]
    cp["Control plane<br/>admin API, console"] --> pg
    cp --> ch
    cp ==>|"signed snapshot"| dp
```

Solid arrows are calls, dotted arrows are events, and the thick arrow is configuration. Only Redis and the provider are on the request path.

| Component | Job | Scales by |
| --- | --- | --- |
| Data plane | Serves `/v1/*`: authentication, policy, limits, cache, routing, provider calls, streaming | More replicas |
| Control plane | Admin API, console, configuration snapshots, key issuance, audit log | Two replicas for availability |
| Ingestor | Turns usage events into ClickHouse rows, settles the budget ledger, records alerts | Consumer group |
| Postgres | Source of truth for tenants, keys, providers, routes, policies and budgets | Managed service or operator |
| Redis | Rate limit and budget counters, exact cache, event stream, change notifications | One primary with a replica |
| ClickHouse | Request log and usage rollups | One node to start |

## A request, step by step

1. **Authenticate.** Look up the key's prefix in the in-memory index and compare an HMAC of the secret in constant time.
2. **Parse.** Validate the body against the OpenAI schema. Unknown fields are kept and passed through.
3. **Resolve.** Turn the `model` alias into a route: its targets, retry policy, timeouts and the policies that apply to this caller.
4. **Check the input.** Run guardrails such as the model allowlist, size limits and PII detection.
5. **Reserve.** In one atomic Redis call, check every rate limit in scope and reserve the most this request could cost against every budget in scope.
6. **Look in the cache.** A hit releases the reservation.
7. **Route.** Pick a healthy target by priority or weight. Skip any with an open circuit breaker.
8. **Call the provider.** Convert to its format, add its credential and apply connect, first-byte, idle and total timeouts.
9. **Respond.** Stream chunks as they arrive. No response headers go out until the provider has produced content, so a failure before that point can still fall back or return a proper error. After it, the stream ends with an error event.
10. **Settle.** Compute the real cost, correct the reservation and emit a usage event.

## Configuration snapshots

The control plane compiles all configuration into one immutable, versioned, signed snapshot. Data plane processes poll for it every 10 seconds and also listen for change notifications, so changes normally land in about a second.

- A process swaps snapshots atomically. Requests in flight finish on the version they started with.
- A snapshot with a bad signature is refused and the current one stays in use.
- The last good snapshot is kept on disk. A process that restarts while the control plane is down starts from it.
- With `TALLYGATE_CONTROLPLANE_CONFIG_DIR`, the control plane loads the config from a directory of YAML files into the store, and the admin API stops changing what the files hold ([ADR 0022](adr/0022-config-from-files.md)).

Revoked keys stop working within 2 seconds while Redis is healthy. Notifications can be lost, so the 10-second poll is the bound when it is not.

## Budgets

Checking a budget and then spending is a race. TallyGate reserves first:

- **The reservation is an upper bound**: a high estimate of the input plus the maximum output, at the highest price among the route's targets. If the caller sets no output limit, TallyGate sets one, so that the bound is real.
- **Reservations are leases.** Each has an id and an expiry. If a process dies mid-request, its reservation returns to the budget by itself.
- **Settling is idempotent**, so a retry cannot charge twice.
- **Retries that may be billed top up the reservation** before they run, and do not run if there is no room.

Redis holds the live counters. Postgres holds the settled ledger, which can rebuild them. If Redis is unavailable, each budget and rate limit follows its own setting: keep serving with approximate local limits, or block.

Money is stored as integer micro-dollars and prices as micro-dollars per million tokens. Costs are summed exactly and rounded up once per provider attempt, as [ADR 0006](adr/0006-money-and-rounding.md) explains.

## Usage pipeline

The data plane emits one versioned event for each request to a Redis stream. The ingestor writes them to ClickHouse in batches and settles the ledger in Postgres.

A crash can happen between any two steps, so batches are recorded before they are written and replayed whole with the same deduplication token. The ledger update and the batch id commit in one Postgres transaction. Replaying a batch therefore changes nothing.

If Redis is unavailable, events wait in a bounded buffer that spills to disk. If that fills too, events are dropped and a metric counts them.

## Tenancy and access

An organisation has teams, a team has projects, and keys belong to a project. Limits, budgets and policies attach at any level, and a request is checked against every level it falls under.

| Role | Can do |
| --- | --- |
| Organisation admin | Everything, including providers, credentials and organisation-wide policy |
| Team admin | The team's projects, keys, members, budgets and limits, within organisation caps |
| Member | Create and revoke keys in the team's projects, view usage |
| Viewer | Read usage and request metadata |
| Billing | Usage, budgets and reports |

## Security

The gateway holds every provider key and sees every prompt. The design assumes a leaked gateway key, a curious tenant and a compromised process.

- **Gateway keys** are stored only as an HMAC, keyed with a secret that is not in the database, and shown once.
- **Provider credentials** use envelope encryption. The outer key stays outside Postgres. The admin API accepts credentials but never returns them.
- **Prompts are not logged** unless a project opts in, with redaction and a retention limit.
- **Every database query** goes through a layer that requires an organisation id.
- **Upstream URLs** are checked when saved and again when connecting, so a changed DNS answer cannot reach internal addresses. Cloud metadata addresses are always refused.
- **The audit log** is insert-only, enforced by the database.

To report a vulnerability, see the [security policy](https://github.com/hellosyed/tallygate/blob/main/SECURITY.md).

## Code layout

One `uv` workspace holds 17 packages that share the `tallygate` namespace. Each may import only what this table lists, and CI enforces it. [ADR 0002](adr/0002-package-graph.md) explains the shape.

| Package | Holds | May import |
| --- | --- | --- |
| `core` | Shared types, errors, ids, money, clock | |
| `config` | Config schemas, snapshots, signing, credential encryption | `core` |
| `telemetry` | Tracing, metrics, async logs | `core` |
| `events` | Usage and audit events, stream helpers | `core` |
| `plugins-api` | Plugin base classes, phases, loader | `core`, `config` |
| `providers` | Provider adapters, HTTP client, SSE codec | `core`, `telemetry` |
| `routing` | Strategies, circuit breakers, retries, fallback | `core`, `config`, `providers`, `telemetry` |
| `limits` | Rate limits, concurrency, budgets | `core`, `config`, `telemetry` |
| `cache` | Exact-match cache and stream replay | `core`, `config`, `plugins-api` |
| `guardrails` | Built-in guardrails | `core`, `plugins-api` |
| `store` | Database models, repositories, migrations | `core`, `config` |
| `dataplane` | The request-serving service | Everything above except `store` |
| `controlplane` | Admin API, snapshot builder, console backend | `core`, `config`, `telemetry`, `events`, `plugins-api`, `store` |
| `ingestor` | Usage consumer and ledger settlement | `core`, `telemetry`, `events`, `store` |
| `sdk` | Typed admin API client | `core` |
| `cli` | `tallygate` and `tallyctl` commands | `core`, `config`, `sdk` |
| `testing` | Fake provider and test helpers | `core`, `providers`, `store` |

## Targets

These are goals to measure before `v0.1.0`, not results. A [first benchmark](adr/0003-upstream-http-client.md#benchmark) of the bare proxy meets the first one easily for whole answers. Streams need several processes at that rate, and [more processes are how the gateway handles more of them](adr/0013-worker-model.md).

- Gateway overhead under 3 ms at the median and 15 ms at the 99th percentile, at 300 requests per second on one process with 2 vCPU and 1 GiB.
- Under 1 ms added per streamed chunk. On an M2 Pro it is [0.87 ms at the median and 2.2 ms at the 99th percentile](adr/0003-upstream-http-client.md#each-chunk-of-a-stream).
- Cache hits under 5 ms at the 99th percentile.
- Memory flat within 10 percent over two hours.

## After the first release

The order is production hardening (single sign-on, more providers, alert delivery), then smarter routing, then Kubernetes-native configuration, then agent and MCP traffic. The MVP leaves room for these and builds none of them early.
