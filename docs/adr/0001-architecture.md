# 0001: Three processes, with no relational database on the request path

Status: accepted, 2026-12-21

## Context

An LLM gateway needs configuration, spend limits and a usage history. The simplest design keeps all three in Postgres and queries it on each request. That ties the availability and latency of every model call to a database, and the usage table grows with traffic.

## Decision

Split the work by how it must behave when something fails:

- A stateless **data plane** serves requests from an in-memory configuration snapshot and one Redis round trip.
- A **control plane** owns configuration in Postgres and publishes signed snapshots.
- An **ingestor** turns usage events into ClickHouse rows and settles the budget ledger.

[Architecture](../architecture.md) describes the result.

## Consequences

- The data plane keeps serving when the control plane or Postgres is down, and can restart from a snapshot on disk.
- Configuration changes are eventually consistent: about a second normally, 10 seconds at worst.
- Live budget counters and the settled ledger are separate, so they must be reconciled. That is the hardest part of the design and gets its own record.
- There are three datastores to run. This is more than a small installation needs, and is the main cost of the design.
