# Run the gateway

The gateway takes requests in the OpenAI format and sends them to a provider. This guide runs it on your machine against the [fake provider](fake-provider.md), so it needs no account and costs nothing.

!!! warning "Not ready for real traffic"
    With a YAML file there is no authentication: anyone who can reach the port can spend your provider's money. That is why it listens on `127.0.0.1` by default. With the [control plane](#config-from-the-control-plane) it checks gateway keys. Limits, budgets, retries and fallbacks are not built yet either way.

`just dev` does the first two steps at once. By hand, start the fake provider in one terminal:

```bash
uv run tallygate fake-provider
```

Start the gateway in another. The fake provider is at a private address, which the gateway refuses unless you allow it:

```bash
TALLYGATE_DATAPLANE_CONFIG_FILE=examples/config/local.yaml \
TALLYGATE_DATAPLANE_ALLOW_PRIVATE_UPSTREAMS=true \
uv run tallygate dataplane
```

Then send it a request:

```bash
curl http://127.0.0.1:8080/v1/chat/completions -d '{
  "model": "chat-default",
  "messages": [{"role": "user", "content": "Hello"}]
}'
```

## Config from the control plane

In production the gateway gets its config from the [control plane](admin-api.md) as signed snapshots ([ADR 0021](../adr/0021-config-snapshots.md)), instead of from a file:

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
- A route that cannot be set up, for example because its provider type is not installed, answers `503 route_unavailable`. The log says why. The other routes work.
- Rate limits, budgets, policies and caches come with the snapshot, but are not applied yet. The log says so when they are loaded.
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

Requests have limits, because one that takes long to read holds up all the others:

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

- **Failures before the first content are ordinary errors**, with a status such as 429 or 504. The gateway waits for the first piece with any content before it sends a status, so a client may see nothing for as long as the provider thinks.
- **Failures after that end the stream with an error event**, `data: {"error": {...}}`, and no `[DONE]`. The OpenAI SDKs raise an exception for it.
- **A client that leaves cancels the request to the provider**, with or without streaming.

Usage is reported in the last chunk if the request has `"stream_options": {"include_usage": true}`. The gateway asks the provider for it in any case, because it has to know what an answer costs.

Each route can set four `timeouts`:

| Field | Limits the time |
| --- | --- |
| `connectMs` | to get a connection to the provider |
| `firstByteMs` | until the provider's answer begins |
| `idleMs` | between two pieces of the answer. Any bytes count, including comments that some providers send to keep the connection open |
| `totalMs` | for everything, including the time that the client takes to read |

## Configuration

The file holds the same [config documents](../reference/config-documents.md) that the control plane will manage later. `examples/config/local.yaml` is a complete one. The process itself takes a few [settings](../reference/settings.md) from the environment.

To use a real provider, change the provider and add a credential that names an environment variable or a file:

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
| `reject` | The caller gets a 400 error that names the parameter |
| `allow` | The parameter is sent. If the provider refuses it, the caller gets that error |

Two names stand for ways to use a parameter: `forced_tool_choice`, for a `tool_choice` that makes the model call a tool, and `prefill`, for a last message from the assistant that the model should continue. [ADR 0009](../adr/0009-parameter-support.md) has the reasons.

For now the file is read once, at the start, and these limits apply:

- Each route sends everything to one deployment, the enabled one with the lowest `priority` number. The others are only checked.
- Something the gateway cannot do yet, such as weighted routing, a cache or a budget, stops it at the start instead of being ignored.
