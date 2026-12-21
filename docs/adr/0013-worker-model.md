# 0013: One data plane process per pod

Status: accepted, 2026-12-21.

## Context

One Python process uses about one processor core, because of the global interpreter lock. There are two ways to use more: several worker processes behind one port, or several pods with one process each.

The gateway mostly waits for providers. Its own work for a request takes about a millisecond of processor time, as [0003](0003-upstream-http-client.md#benchmark) shows, so one process goes a long way with those. Streams are different: every chunk costs processor time, and one process is full at an estimated 14,000 chunks per second.

## Decision

- **One process with one event loop per pod**, to start with. More traffic means more pods.
- **More streams also mean more pods.** `aiohttp` would save about a sixth of the processor time of a stream, which is [not worth changing the client for](0003-upstream-http-client.md#each-chunk-of-a-stream).
- `uvloop` and `httptools`, which are faster than the pure Python versions and need no changes to the code.
- Work that depends on the size of a body goes to a thread when the body is large. A test fails if a callback holds up the event loop for more than 50 ms.

## Consequences

- Everything a process knows is in one place: the configuration snapshot, open connections, circuit breaker states and metrics. There is one value for each pod to look at, not one for each worker.
- **Streaming decides how many pods are needed**, not requests per second. 300 requests per second with streams of 300 chunks would take about seven on the computer that was measured. Not decoding chunks that nothing has to look at [lowered that by only about 5 percent](0003-upstream-http-client.md#each-chunk-of-a-stream).
- When a process dies or stalls, one pod is affected, and Kubernetes already knows what to do about that.
- Memory for the configuration is not shared, so many small pods use more of it than one large pod with workers would.
- The JSON parser keeps the interpreter lock while it reads, so a thread does not help against a request with very many tiny parts. **Requests therefore have [limits](#limits-on-requests)**, which are checked before anything is parsed. If somebody needs more, parsing has to move to another process.
- Python's garbage collector now and then stops everything to look at all objects, which took 10 to 27 ms on an M2 Pro, however small the request was. Most of those objects are there from the start and never go away, so the gateway tells the collector to leave them out. That brought it down to between 0 and 2 ms in most cases, and 9 ms at most.
- To be looked at again when the performance report is written, with the final set of features and in a real container.

## Limits on requests

| | Limit |
| --- | --- |
| Messages | 2,500 |
| Fields, objects and lists | 15,000 |
| Items in lists | 200,000 |

The last two share one allowance: a request with half of the parts may have half of the items. A tool call with its result has 16 parts, and a tool often has 20 to 100, so one request has room for 100 tools of 80 parts and 300 tool calls.

The first limits were 10,000, 100,000 and 500,000. They were chosen on an M2 Pro. GitHub's runners are two to three times slower, and there the test that allows 50 ms saw up to 73 ms for 10,000 messages. Requests full of tool calls were worse, with up to 174 ms, and no test covered them. The new limits were chosen on those runners, with Python 3.12 and 3.13. These are the numbers of the slowest one out of twelve or more, with 15 requests of each kind on each, exactly at the limit:

| | In the test, median (longest) | On its own, median (longest) |
| --- | --- | --- |
| 2,500 messages of 800 characters | 22 ms (30) | 9 ms (17) |
| Content parts, in one message or in many | 20 ms (24) | 6 ms (11) |
| Tools | 19 ms (22) | 5 ms (8) |
| Tool calls, with or without results | 23 ms (28) | 7 ms (9) |
| Tokens to embed | 23 ms (29) | 17 ms (23) |
| Texts to embed | 30 ms (34) | 21 ms (32) |

*On its own* is how long a timer in the gateway had to wait, with the gateway in its own process. The test shows more, because its client and its provider share the process, and because the debug mode of `asyncio`, which it needs, lets the work of a thread add up. The first request of a new process holds it for about 50 ms once, however small it is, and is not in the last column.

**The number of bytes matters too, and the limit of 32 MiB does not keep to 50 ms.** On the same runners, each on its own:

| | Median (longest) |
| --- | --- |
| An image of 20 MB | 18 ms (26) |
| 30 MB of ordinary text in 2,500 messages | 42 ms (77) |
| 4 MB of nothing but escaped quotes | 16 ms (25) |
| 32 MB of nothing but escaped quotes | 99 ms (108) |

The default is this high for images, which are quick to read. That much text is far more than a model can take. Whether to lower it, or to limit text separately, is open. `TALLYGATE_DATAPLANE_MAX_REQUEST_BYTES` changes it.
