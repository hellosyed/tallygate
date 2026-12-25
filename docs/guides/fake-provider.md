# Fake provider

A model provider that runs on your machine, costs nothing and misbehaves on request. Tests use it for everything a real provider does only occasionally: rate limits, errors, slow answers and streams that stop halfway.

```bash
uv run tallygate fake-provider
```

It listens on `http://127.0.0.1:9090`. Use `--host` and `--port` to change that.

| Path | Format |
| --- | --- |
| `POST /v1/chat/completions` | OpenAI |
| `POST /v1/embeddings` | OpenAI |
| `GET /v1/models` | OpenAI |
| `POST /v1/messages` | Anthropic |
| `GET /fake/stats` | Counters, see below |

## Scripting a request

Put instructions after `fake/` in the model name:

```bash
curl http://127.0.0.1:9090/v1/chat/completions -d '{
  "model": "fake/tokens=5,ttft=300ms,gap=50ms",
  "messages": [{"role": "user", "content": "Hello"}],
  "stream": true
}'
```

An `x-fake-script` header does the same and replaces whatever the model name says. A mistake in a script is a 400 error, so that a typo does not look like success.

| Instruction | Meaning |
| --- | --- |
| `latency=300ms` | Wait before sending anything |
| `ttft=100ms` | In a stream, wait before the first token |
| `gap=20ms` | In a stream, wait between tokens |
| `tokens=200` | The length of the answer. One word is one token, and the default is 10 |
| `tools=2` | Call the first two tools of the request, with made-up arguments. A request that ends with the results of tools gets text |
| `thinking=50` | Think for 50 tokens first. Only in the Anthropic format |
| `fail=429` | Answer with this status. `fail=429@0.1` does so for one request in ten |
| `retry_after=2s` | Add a `Retry-After` header to the failure |
| `stall_after=5` | Go silent after 5 tokens and keep the connection open |
| `drop_after=5` | Close the connection after 5 tokens |
| `error_after=5` | Send an error event after 5 tokens |

Times are in `ms` or `s`. Answers depend only on the request, and random failures come in the same order each time the provider starts.

## Counters

`GET /fake/stats` tells what happened to the requests so far. `cancelled` counts clients that left before the end, which is how the tests know that TallyGate stops paying for answers nobody is waiting for. `models` counts requests by the model they asked for, which shows which of a route's targets the gateway tried.

```json
{"requests": 3, "active": 0, "completed": 1, "failed": 1, "cancelled": 1, "models": {"fake/tokens=5": 3}}
```

## What it refuses

In the Anthropic format it answers with a 400 error where Anthropic's current models do: for `temperature` and other sampling parameters, unknown fields, a forced tool choice, a last message from the assistant, tool calls without their results, and empty texts. Older models accept some of this.

Thinking has a signature that depends on the whole conversation before it, as the real one does. A request that returns the thinking after changing anything earlier is refused.

The OpenAI format has no such checks.

## What it does not do

The text is always the same few words, and nothing looks at images. The formats are written from the providers' documentation, not recorded from their live APIs.
