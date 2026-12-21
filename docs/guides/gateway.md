# Run the gateway

The gateway takes requests in the OpenAI format and sends them to a provider. This guide runs it on your machine against the [fake provider](fake-provider.md), so it needs no account and costs nothing.

!!! warning "Not ready for real traffic"
    There is no authentication: anyone who can reach the port can spend your provider's money. That is why it listens on `127.0.0.1` by default. Limits, budgets, retries and fallbacks are not built yet either.

Start the fake provider in one terminal:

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

## What it serves

| Path | Notes |
| --- | --- |
| `POST /v1/chat/completions` | Fields the gateway does not know are passed on |
| `POST /v1/embeddings` | |
| `GET /v1/models` | The names of the routes, which are the model names to use in requests |

Errors have OpenAI's shape, so the SDKs raise their usual exceptions. When a request is wrong, `param` says where, such as `messages[0].content`. An error never repeats what the request said.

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

For now the file is read once, at the start, and these limits apply:

- Providers must speak the OpenAI format: `openai`, `openai_compatible` or `fake`.
- Each route sends everything to one deployment, the enabled one with the lowest `priority` number. The others are only checked.
- Something the gateway cannot do yet, such as weighted routing, a cache or a budget, stops it at the start instead of being ignored.
