# 0003: httpx2 for upstream calls, behind an interface

Status: accepted, 2026-12-21. Benchmark added the same day, and measurements of each chunk with the provider adapters.

## Context

The data plane holds many long streaming responses open at once, so its HTTP client affects both latency and reliability. `httpx` has seen limited activity. Pydantic now maintains `httpx2`, a continuation of it, and the current OpenAI and Anthropic Python SDKs both depend on that. `aiohttp` is the main alternative.

Provider URLs are set by administrators, so the client also has to prevent server-side request forgery. Checking the address when a URL is saved is not enough: DNS can answer differently later.

## Decision

- Use `httpx2`, behind a small interface owned by the `providers` package. The implementation calls its connection layer, `httpcore2`, directly. That is where a connection is made, so it is where the check belongs, and it is public API there. The layer above adds things a gateway must not have: cookies kept between callers, and proxies and credentials read from the environment.
- Keep it unless `aiohttp` is clearly faster behind the same interface. The [benchmark](#benchmark) says it is not for whole answers. It is for streams, and [more processes are the answer to that](#each-chunk-of-a-stream), not another client.
- Resolve and check the address in the transport itself, then connect to that checked address while keeping the original host name for TLS.
- Refuse a name if **any** of its addresses is forbidden, instead of skipping those.
- Private addresses need explicit permission, for model servers in the same network. **Link-local and cloud metadata addresses are never allowed**, also not with that permission: no provider lives there, and what does live there hands out credentials.
- Never follow a redirect.
- Check a provider's URL when it is saved as well, with the same rules, so that a mistake is refused at once instead of at the first request. The rules live in `tallygate.core.addresses`, which both the gateway and the control plane use. An address in the URL is checked as it is. A name is looked up, and refused if any of its addresses is. A name that cannot be looked up within 2 seconds is saved: the control plane may not see the same DNS as the gateway, which checks again when it connects. The control plane has its own `allow_private_upstreams` setting, off by default like the gateway's.

## Benchmark

What the gateway adds to a request, compared with sending it straight to the fake provider. Clearly faster was defined before the run as a fifth of the overhead target: 0.6 ms at the median, or 3 ms at the 99th percentile.

| | Target | `httpcore2` | `aiohttp` |
| --- | --- | --- | --- |
| Whole answers, 300 per second, median | 3 ms | 0.42 ms (0.34 to 0.47) | 0.21 ms (0.12 to 0.33) |
| Whole answers, 99th percentile | 15 ms | 1.4 ms (-0.7 to 2.4) | 1.2 ms (-0.3 to 2.5) |
| Whole answers, processor time each | | 1.17 ms (1.17 to 1.21) | 0.78 ms (0.76 to 0.81) |
| Streams, 60 per second, first word, median | | 0.9 ms (0.6 to 1.2) | 1.0 ms (0.4 to 1.1) |
| Streams, first word, 99th percentile | | 2.6 ms (0.4 to 8.0) | 1.9 ms (-0.9 to 14.2) |
| Streams of 50 chunks, processor time each | | 6.1 ms (5.9 to 6.4) | 5.2 ms (4.5 to 5.5) |

Each number is the median of five rounds, with the lowest and highest round in brackets. Below zero means that the direct requests happened to be slower.

`aiohttp` uses about a third less processor time for a whole answer, but saves only 0.2 ms at the median. That is not worth moving the address check, which is security code, to another library.

**Streams cost much more than whole answers.** One process was also given more and more streams of 50 chunks, once at each rate for four seconds, through `httpcore2`:

| Streams per second | Chunks per second | First word added, median | Processor time per stream | Of one core |
| --- | --- | --- | --- | --- |
| 60 | 3,000 | 0.6 ms | 6.4 ms | 39% |
| 120 | 6,000 | 0.4 ms | 4.2 ms | 51% |
| 160 | 8,000 | 0.6 ms | 3.9 ms | 63% |
| 200 | 10,000 | 0.7 ms | 3.5 ms | 70% |

The median did not rise up to 10,000 chunks per second. The 99th percentile was within 4 ms of the direct requests, except at 160 streams, where it was 22 ms above them. A process can use only one core, so it cannot do much more than about 14,000. That is an estimate from the processor time, not a measurement. With answers of 300 chunks it means about 45 streams per second for each process, so **300 streamed requests per second would need several processes**. The time added to each chunk was measured [later](#each-chunk-of-a-stream).

How it was measured:

- `just load` on 2026-12-21: a fake provider that answers after 300 ms, five seconds per run, clients taking turns.
- Apple M2 Pro with 10 cores, macOS, Python 3.13.2, `httpcore2` 2.18.1, `aiohttp` 3.14.5, `uvicorn` 0.58.0, `uvloop` 0.24.0.
- **The computer was busy**: a load average of 4 to 6 and 25 of 27 GB of swap in use. The 99th percentiles in particular say more about that than about the clients. In the first run, the direct requests of one round of streams stalled for 4.6 seconds, so the streams were measured again. The table has the second run for them.
- **This is not the target's setup**, which is a container with two processors and 1 GiB. Everything ran on one computer, without limits. Authentication, limits, budgets and usage events do not exist yet and will add to these numbers.
- The `aiohttp` version does not check addresses, which slightly favours it.

### Each chunk of a stream

Most chunks need no change, so the gateway now passes them on without reading them once the first words have arrived. It still reads every chunk that has usage, an error or the end of a choice, and every chunk from Claude, which has to be converted. Everything that arrives together is also sent on together, and one timeout is moved along instead of making a new one for each chunk.

**This saved little.** The version before the adapters and the new one took turns, four rounds each:

| Processor time each | Before | After |
| --- | --- | --- |
| Whole answers | 1.25 ms (1.23 to 1.26) | 1.22 ms (1.18 to 1.26) |
| Streams of 50 chunks | 6.29 ms (6.19 to 6.35) | 5.96 ms (5.61 to 6.36) |

That is about 5 percent for streams, and the rounds overlap. Reading and writing JSON was never the main cost. `just load` now has a bare proxy too, which uses the same server and the same client and looks at nothing. The time added to each chunk comes from a provider that writes into every chunk when it sent it:

| | Target | `httpcore2` | `aiohttp` | Bare proxy on `httpcore2` |
| --- | --- | --- | --- | --- |
| Each chunk, median | 1 ms | 0.87 ms (0.82 to 0.97) | 0.55 ms (0.50 to 0.61) | 0.76 ms (0.57 to 0.85) |
| Each chunk, 99th percentile | | 2.2 ms (1.6 to 2.6) | 1.3 ms (0.7 to 1.7) | 1.5 ms (1.3 to 2.0) |
| Streams of 50 chunks, processor time each | | 6.2 ms (5.9 to 6.4) | 5.2 ms (5.0 to 5.3) | 5.5 ms (5.3 to 5.7) |

- **The target of 1 ms is met at the median, but only just, and not at the 99th percentile.**
- About nine tenths of the processor time is spent in the server and the client, not in the gateway's own code. Only another client or more processes can change much.
- **For streams, `aiohttp` is faster**: by 0.3 ms for each chunk and with about a sixth less processor time. The rule above, a fifth of the target, was set for whole answers. Applied to the target for chunks it would be 0.2 ms, and `aiohttp` would pass it.
- **The gateway stays on `httpcore2` all the same.** Changing the client means writing and testing the address check again, which is security code, to save a sixth. The answer to more streams is more processes, which is [one per pod](0013-worker-model.md).
- Skipping a timeout that `httpcore2` sets up for every read would save another 3 percent. It needs a private attribute, in the code that checks addresses, and is not worth that.

These numbers are from `just load` on 2026-12-21, on the same computer with 26 of 27 GB of swap in use and a load average of 2. The same command before the change gave 5.9 ms (5.6 to 6.2) for a stream and 0.89 ms for a whole answer, so it seems to show a loss. The computer was faster at that time: the old code also takes 1.25 ms for a whole answer now. Only versions that take turns can be compared.

## Consequences

- The choice is reversible, at the price of not using client-specific features in adapters.
- A company that requires an outgoing proxy cannot use one yet. A proxy resolves names itself, so the check would have to move there.
- Only HTTP/1.1 is used. HTTP/2 can be switched on later without changing the interface.
- The custom transport is security-sensitive code to maintain and test, including against a DNS answer that changes between the check and the connection.
