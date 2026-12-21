# 0013: One data plane process per pod

Status: accepted, 2026-12-21.

## Context

One Python process uses about one processor core, because of the global interpreter lock. There are two ways to use more: several worker processes behind one port, or several pods with one process each.

The gateway mostly waits for providers. Its own work for a request takes about a millisecond of processor time, as [0003](0003-upstream-http-client.md#benchmark) shows, so one process goes a long way with those. Streams are different: every chunk costs processor time, and one process is full at an estimated 14,000 chunks per second.

## Decision

- **One process with one event loop per pod**, to start with. More traffic means more pods.
- `uvloop` and `httptools`, which are faster than the pure Python versions and need no changes to the code.
- Work that depends on the size of a body goes to a thread when the body is large. A test fails if a callback holds up the event loop for more than 50 ms.

## Consequences

- Everything a process knows is in one place: the configuration snapshot, open connections, circuit breaker states and metrics. There is one value for each pod to look at, not one for each worker.
- **Streaming decides how many pods are needed**, not requests per second. 300 requests per second with streams of 300 chunks would take about seven on the computer that was measured. Not decoding chunks that nothing has to look at [lowered that by only about 5 percent](0003-upstream-http-client.md#each-chunk-of-a-stream).
- When a process dies or stalls, one pod is affected, and Kubernetes already knows what to do about that.
- Memory for the configuration is not shared, so many small pods use more of it than one large pod with workers would.
- The JSON parser keeps the interpreter lock while it reads, so a thread does not help against a request with hundreds of thousands of tiny parts: 130,000 tiny messages held up everything else for about 100 ms. **A request may therefore have at most 10,000 messages**, and 100,000 fields, objects and lists or 500,000 list items in total. Requests over that are refused before they are parsed. At the limit, reading a request holds up the others for about 25 ms on an M2 Pro. If somebody needs more, parsing has to move to another process.
- To be looked at again when the performance report is written, with the final set of features and in a real container.
