# 0003: httpx2 for upstream calls, behind an interface

Status: accepted, 2026-12-21. Benchmark results to be added with the first data plane.

## Context

The data plane holds many long streaming responses open at once, so its HTTP client affects both latency and reliability. `httpx` has seen limited activity. Pydantic now maintains `httpx2`, a continuation of it, and the current OpenAI and Anthropic Python SDKs both depend on that. `aiohttp` is the main alternative.

Provider URLs are set by administrators, so the client also has to prevent server-side request forgery. Checking the address when a URL is saved is not enough: DNS can answer differently later.

## Decision

- Use `httpx2`, behind a small interface owned by the `providers` package. The implementation calls its connection layer, `httpcore2`, directly. That is where a connection is made, so it is where the check belongs, and it is public API there. The layer above adds things a gateway must not have: cookies kept between callers, and proxies and credentials read from the environment.
- Measure it against `aiohttp` as soon as there is a proxy to measure, and record the numbers here. If `aiohttp` is clearly faster, change the implementation behind the interface.
- Resolve and check the address in the transport itself, then connect to that checked address while keeping the original host name for TLS.
- Refuse a name if **any** of its addresses is forbidden, instead of skipping those.
- Private addresses need explicit permission, for model servers in the same network. **Link-local and cloud metadata addresses are never allowed**, also not with that permission: no provider lives there, and what does live there hands out credentials.
- Never follow a redirect.

## Consequences

- The choice is reversible, at the price of not using client-specific features in adapters.
- A company that requires an outgoing proxy cannot use one yet. A proxy resolves names itself, so the check would have to move there.
- Only HTTP/1.1 is used. HTTP/2 can be switched on later without changing the interface.
- The custom transport is security-sensitive code to maintain and test, including against a DNS answer that changes between the check and the connection.
