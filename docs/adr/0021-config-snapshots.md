# 0021: Config reaches the gateway as signed snapshots

Status: accepted, 2026-12-25

## Context

The gateway must keep serving when the control plane or Postgres is down, so it never reads the store itself ([ADR 0001](0001-architecture.md)). It still needs everything the store holds about requests: gateway keys, providers and their credentials, deployments with prices, routes, policies, limits and budgets. A revoked key has to stop working everywhere within about two seconds, and a gateway that restarts during an outage has to come back with the config it had.

## Decision

### One immutable snapshot

The control plane compiles the whole config into one snapshot. Its parts:

| Part | What it holds |
| --- | --- |
| Keys | Prefix, the HMAC of the secret, project and team, scopes, allowed routes, address allowlist, expiry, and the key it was first rotated from |
| Credentials | Ciphertext only, as stored ([ADR 0017](0017-credential-encryption.md)) |
| Providers, deployments, routes | As the admin API shows them, with prices |
| Policies, rate limits, budgets | As the admin API shows them |

- Revoked keys are left out, so they simply do not exist for the gateway. Expired keys stay in with their expiry, and the gateway judges the time itself: a snapshot does not change when a key expires.
- Each key carries the first key of its rotation chain, so that limits on a key also apply to the keys rotated from it ([ADR 0019](0019-roles-and-audit.md)).
- Users, sessions, admin tokens and the audit log are never in it.

The compiler reads everything in one `REPEATABLE READ` transaction, so a snapshot never mixes two states of the config. Without an organisation, or when the store fails, it answers with an error and never with an empty snapshot, which would take every key away.

### Same config, same bytes

- A snapshot is JSON with sorted keys, no spaces, and every list sorted by id. It holds no time of compilation.
- So the same config always gives the same bytes, and its SHA-256 is its identity. That hash is the `ETag`.

### Versions only go up

- The first time the control plane serves a new hash, it records it in `config_versions` with the next version number. Every snapshot carries its version.
- A gateway refuses a version lower than the one it has, and the same version with another hash. Otherwise a signed but old snapshot, replayed to it, could bring a revoked key back.
- Two control planes that compile different configs at the same moment can give the older one the higher number. The next poll gives the newer config a higher one again, so this lasts one poll.

### Signed, and checked before it is read

- The control plane signs the exact bytes it sends with HMAC-SHA256. The gateway checks the signature before it parses anything, and refuses the whole snapshot if it does not match, or if its format is unknown. The old snapshot stays in use.
- One shared secret, the internal secret, is set on both sides. The signing key and the token that the gateway sends to fetch snapshots are both derived from it with HMAC under different labels. So somebody who reads the token on the network cannot sign snapshots with it.
- The secret is a list, newest first: snapshots are signed with the first and accepted with any, so it can be changed without downtime.

### Served on its own port

`GET /internal/v1/snapshot` is on port 8082, in an app of its own. It is not part of the admin API: it is not in its OpenAPI description, the client generated from it, or its roles. It answers `304` for `If-None-Match` with the current hash.

### How changes reach the gateway

- Every gateway polls every 10 seconds.
- After a change to anything in the snapshot is committed, the control plane also publishes a message on the Redis channel `tallygate:config`. A gateway that hears it polls at once. The message says nothing but that something changed: what the gateway loads always comes from the control plane, signed. Signing in, users and admin tokens are not in the snapshot, so they publish nothing.
- Publishing happens after the commit. Before it, a gateway could fetch the old snapshot and then wait for the next poll. A failure to publish is logged and does not fail the change.
- A gateway polls again whenever it subscribes, because messages sent while it was not listening are lost. The Redis client subscribes again by itself after it reconnects, and the server confirms each subscription, so the gateway polls on that confirmation.
- So a revoked key stops working within about two seconds while Redis is healthy, and within the 10-second poll when it is not.

### Kept on disk

- A gateway writes every snapshot it accepts to disk: to a temporary file first, flushed, then renamed over the last one, readable by its own user only.
- At start, it loads that file before asking the control plane, and checks its signature again.
- It is ready only once it has a snapshot, from the control plane or from disk. It does not need the control plane to be up.
- In Kubernetes the file is on an `emptyDir` volume by default. That survives a container restart but not a pod that moves to another node; a persistent volume survives both.

### Swapped whole

- A gateway builds what it needs from a snapshot, such as routes with their adapters, before it swaps. It then swaps one reference.
- Each request takes that reference once, at its start, and keeps it to its end, also while it streams.
- Connections to providers that are in both snapshots are kept. Those to providers that are gone are closed once no request uses them.

### Problems with one route stay with that route

A route that cannot be built is unavailable, and the rest of the snapshot is loaded. This applies to an unknown provider type, a credential that cannot be decrypted, or a route with nothing it can serve. Refusing the whole snapshot would also hold back every revocation behind it.

### Carried before it is enforced

Limits, budgets and policies are in the snapshot before the gateway enforces them. The gateway logs a warning for each one it loads and does not yet apply, and the guide says so.

## Consequences

- A gateway holds the pepper, to match keys, the key-encryption keys, to decrypt credentials, and the internal secret. Somebody who takes over a gateway has all three. That was already true of the credentials, which the gateway has to send to providers.
- HMAC is symmetric: a gateway could sign a snapshot for another gateway. Signatures from the control plane alone need public-key signatures or mutual TLS, which is later work.
- A gateway with an empty disk accepts any correctly signed version, also an old one.
- The control plane compiles the snapshot for every poll that does not match. For one organisation that is a few small queries every 10 seconds per gateway.
